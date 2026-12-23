using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading;
using TrRebootTools.ModManager.Mod;
using TrRebootTools.Shared;
using TrRebootTools.Shared.Cdc;

internal static class Program
{
    private const int ProtocolVersion = 1;
    private const ulong AllLocales = ulong.MaxValue;
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        PropertyNameCaseInsensitive = true
    };

    private sealed record Request(string Game, string Workspace, string Cache, string? Language, ModInput[] Mods);
    private sealed record ModInput(string Name, string Path);
    private sealed record Claim(string Source, string Key, bool Conflict = false);
    private sealed record ModManifest(string Name, Claim[] Claims);
    private sealed class Progress : ITaskProgress
    {
        private const int StagesPerMod = 6;
        private double _previous;
        private int _modCount;
        private int _itemCount;
        private int _completedItems;
        private int _stageIndex = -1;
        private int _modNumber;
        private double _overall;

        public void BeginBatch(int modCount, bool flatten)
        {
            _modCount = modCount;
            _itemCount = modCount + (flatten ? 1 : 0);
        }

        public void BeginItem()
        {
            _stageIndex = -1;
            _modNumber = _completedItems < _modCount ? _completedItems + 1 : 0;
        }

        public void CompleteItem()
        {
            _completedItems++;
            _stageIndex = -1;
            EmitProgress(0);
        }

        public void CompleteBatch()
        {
            _completedItems = _itemCount;
            _stageIndex = -1;
            EmitProgress(0);
        }

        public void Begin(string statusText)
        {
            _previous = 0;
            if (_itemCount > 0)
                _stageIndex++;
            EmitProgress(0, statusText);
        }
        public void Report(float progress)
        {
            if (progress - _previous >= 0.02)
            {
                _previous = progress;
                EmitProgress(progress);
            }
        }
        public void End() => EmitProgress(1);

        private void EmitProgress(double value, string? message = null)
        {
            double? overall = null;
            if (_itemCount > 0)
            {
                double fraction = _stageIndex < 0 ? 0 : Math.Clamp((_stageIndex + value) / StagesPerMod, 0, 1);
                _overall = Math.Max(_overall, Math.Min(1, (_completedItems + fraction) / _itemCount));
                overall = _overall;
            }
            Emit(new { kind = "progress", message, progress = value, overall_progress = overall, mod_number = _modNumber, total_mods = _modCount });
        }
    }

    private static void Emit(object value) => Console.WriteLine(JsonSerializer.Serialize(value, JsonOptions));

    public static int Main(string[] args)
    {
        string? currentMod = null;
        using var cancellation = new CancellationTokenSource();
        Console.CancelKeyPress += (_, e) => { e.Cancel = true; cancellation.Cancel(); };
        try
        {
            if (args.Length == 1 && args[0] == "version")
            {
                Emit(new { kind = "version", protocol = ProtocolVersion, upstream = "a79c48b75f1ffaaf623dc73a625211bf98ff0504" });
                return 0;
            }
            if (args.Length != 1 || (args[0] != "inspect" && args[0] != "build"))
                throw new ArgumentException("Expected version, inspect or build");
            var request = JsonSerializer.Deserialize<Request>(Console.In.ReadToEnd(), JsonOptions)
                ?? throw new InvalidDataException("Missing request");
            if (!Enum.TryParse(request.Game, out CdcGame game) || game == CdcGame.Avengers || !Enum.IsDefined(game))
                throw new ArgumentException("Unsupported game");
            if (!string.IsNullOrEmpty(request.Language))
                CultureInfo.CurrentUICulture = CultureInfo.GetCultureInfo(request.Language);
            else
                CultureInfo.CurrentUICulture = CultureInfo.InvariantCulture;
            var progress = new Progress();
            Directory.CreateDirectory(request.Cache);
            var cache = new ResourceUsageCache();
            progress.Begin("Opening base game archives...");
            using (var stock = ArchiveSet.Open(request.Workspace, true, false, game))
            {
                if (stock.Archives.Count == 0)
                    throw new InvalidDataException("No supported game archives found");
                bool loaded = false;
                progress.Begin("Loading resource usage cache...");
                try { loaded = cache.Load(request.Cache); }
                catch (Exception ex) when (ex is IOException or ArgumentException) { cache = new(); }
                if (!loaded)
                {
                    cache.AddArchiveSet(stock, () => ArchiveSet.Open(request.Workspace, true, false, game), progress, cancellation.Token);
                    progress.Begin("Saving resource usage cache...");
                    var temporary = Path.Combine(request.Cache, Guid.NewGuid().ToString("N"));
                    Directory.CreateDirectory(temporary);
                    try
                    {
                        cache.Save(temporary);
                        File.Move(Path.Combine(temporary, "resourceusage.bin"), Path.Combine(request.Cache, "resourceusage.bin"), true);
                    }
                    finally { Directory.Delete(temporary, true); }
                }
            }
            progress.Begin("Opening game and mod archives...");
            using var archives = ArchiveSet.Open(request.Workspace, true, true, game);
            var installer = new ModInstaller(archives, cache, appendOnlyBuild: args[0] == "build");
            if (args[0] == "inspect")
            {
                progress.Begin("Resolving resource usage including installed archives...");
                var fullCache = installer.GetFullResourceUsageCache();
                var manifests = new List<ModManifest>();
                foreach (var mod in request.Mods)
                {
                    cancellation.Token.ThrowIfCancellationRequested();
                    currentMod = mod.Name;
                    progress.Begin($"Inspecting resources for {mod.Name}...");
                    using var package = new FolderModPackage(mod.Name, mod.Path, true, archives, fullCache, collectDuplicateResources: true);
                    if (package.Variations.Count != 0)
                        throw new InvalidDataException($"Select a variation for {mod.Name} before inspection");
                    var claims = package.FileClaims()
                        .Select(pair => new Claim(Path.GetRelativePath(mod.Path, pair.Path), $"file/{pair.Key.NameHash:x16}/{pair.Key.Locale:x16}", pair.Conflict))
                        .Concat(package.ResourceClaims().SelectMany(pair =>
                        {
                            var key = pair.Key;
                            IEnumerable<ulong> locales = key.Locale == AllLocales
                                ? fullCache.GetResourceLocales(key.Type, key.Id) ?? new[] { AllLocales }
                                : new[] { key.Locale };
                            return locales.Append(key.Locale).Distinct().Select(locale =>
                                new Claim(Path.GetRelativePath(mod.Path, pair.Path), $"resource/{(int)key.Type}/{key.Id}/{locale:x16}", pair.Conflict));
                        })).Distinct().ToArray();
                    manifests.Add(new ModManifest(mod.Name, claims));
                    currentMod = null;
                }
                Emit(new { kind = "result", mods = manifests });
            }
            else
            {
                int installed = 0;
                progress.BeginBatch(request.Mods.Length, archives.GetActiveFlattenedModArchiveIdentity() != null);
                foreach (var mod in request.Mods)
                {
                    cancellation.Token.ThrowIfCancellationRequested();
                    currentMod = mod.Name;
                    progress.BeginItem();
                    progress.Begin($"Preparing mod resources for {mod.Name}...");
                    if (installer.InstallFromFolder(mod.Name, mod.Path, progress, cancellation.Token) != null)
                        installed++;
                    progress.CompleteItem();
                    currentMod = null;
                }
                var flattened = archives.GetActiveFlattenedModArchiveIdentity();
                if (flattened != null && installed > 0)
                {
                    progress.BeginItem();
                    progress.Begin("Preparing flattened mod archive...");
                    installer.UpdateFlatModArchive(progress, cancellation.Token);
                    archives.CloseStreams();
                    using var stream = File.OpenRead(Path.Combine(request.Workspace, flattened.FileName));
                    var header = new BinaryReader(stream);
                    header.ReadInt32();
                    header.ReadInt32();
                    int parts = header.ReadInt32();
                    string prefix = flattened.FileName[..^"000.tiger".Length];
                    foreach (string part in Directory.EnumerateFiles(request.Workspace, prefix + "???.tiger"))
                    {
                        string number = Path.GetFileName(part).Substring(prefix.Length, 3);
                        if (int.TryParse(number, out int index) && index >= parts)
                            File.Delete(part);
                    }
                    progress.CompleteItem();
                }
                archives.CloseStreams();
                progress.CompleteBatch();
                Emit(new { kind = "result", installed });
            }
            return 0;
        }
        catch (Exception ex)
        {
            Emit(new { kind = "error", message = currentMod == null ? ex.Message : $"{currentMod}: {ex.Message}" });
            Console.Error.WriteLine(ex);
            return 1;
        }
    }
}
