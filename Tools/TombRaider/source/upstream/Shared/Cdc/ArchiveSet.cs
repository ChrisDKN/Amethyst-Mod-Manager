using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Threading;
using TrRebootTools.Shared.Cdc.Avengers;
using TrRebootTools.Shared.Cdc.Rise;
using TrRebootTools.Shared.Cdc.Shadow;
using TrRebootTools.Shared.Cdc.Tr2013;
using TrRebootTools.Shared.Util;

namespace TrRebootTools.Shared.Cdc
{
    public abstract class ArchiveSet : IDisposable
    {
        public const string ModArchivePrefix = "bigfile._mod.";
        public const string OriginalGameArchivePrefix = "bigfile._orig.";

        private readonly object _lock = new();
        private readonly Dictionary<(int Id, int SubId), Archive> _archives = new();
        private readonly List<Archive> _duplicateArchives = [];
        private readonly Dictionary<ArchiveFileKey, ArchiveFileDescriptor> _files = new();

        public static ArchiveSet Open(string folderPath, bool includeGame, bool includeMods, CdcGame game)
        {
            return game switch
            {
                CdcGame.Tr2013   => new Tr2013ArchiveSet(folderPath, includeGame, includeMods),
                CdcGame.Rise     => new RiseArchiveSet(folderPath, includeGame, includeMods),
                CdcGame.Shadow   => new ShadowArchiveSet(folderPath, includeGame, includeMods),
                CdcGame.Avengers => new AvengersArchiveSet(folderPath, includeGame, includeMods),
                _ => throw new NotSupportedException()
            };
        }

        protected ArchiveSet(string folderPath, bool includeGame, bool includeMods)
        {
            FolderPath = folderPath;

            EnsureFlattenedModArchiveBackup();

            Dictionary<int, ArchiveMetaData> metaDatas = new();
            foreach (string nfoFilePath in Directory.EnumerateFiles(folderPath))
            {
                if (!nfoFilePath.EndsWith(".nfo") && !nfoFilePath.EndsWith(".nfo.disabled"))
                    continue;

                ArchiveMetaData metaData = ArchiveMetaData.Load(nfoFilePath);
                metaDatas[metaData.DlcIndex] = metaData;
            }

            foreach (string archiveFilePath in Directory.EnumerateFiles(folderPath, "*.000.tiger", SearchOption.AllDirectories))
            {
                if (!ShouldLoad(archiveFilePath, includeGame, includeMods))
                    continue;

                using Stream stream = Archive.InstantiateArchive(archiveFilePath, null, Game).OpenPart(archiveFilePath, 0, FileMode.Open, FileAccess.Read);
                using BinaryReader reader = new(stream);
                var header = reader.ReadStruct<Archive.ArchiveHeader>();
                ArchiveMetaData? metaData = metaDatas?.GetValueOrDefault(header.Id);
                if (metaData != null || !SupportsMetaData)
                    Load(archiveFilePath, metaData);
            }

            foreach (Archive archive in GetSortedArchives())
            {
                foreach (ArchiveFileDescriptor file in archive.Files)
                {
                    _files[file] = file;
                }
            }
        }

        public abstract CdcGame Game { get; }

        protected abstract bool SupportsMetaData { get; }

        public string FolderPath
        {
            get;
        }

        public IReadOnlyCollection<Archive> Archives => _archives.Values;

        public IReadOnlyCollection<Archive> DuplicateArchives => _duplicateArchives;

        public Archive? GetArchive(int id, int subId)
        {
            return _archives.GetValueOrDefault((id, subId));
        }

        public IReadOnlyCollection<ArchiveFileDescriptor> Files => _files.Values;

        private void EnsureFlattenedModArchiveBackup()
        {
            string? archiveFileName = GetActiveFlattenedModArchiveIdentity()?.FileName;
            if (archiveFileName == null)
                return;

            string archiveFilePath = Path.Combine(FolderPath, archiveFileName);
            string backupFilePath = Path.Combine(FolderPath, OriginalGameArchivePrefix + archiveFileName);
            if (File.Exists(archiveFilePath) && !File.Exists(backupFilePath))
            {
                string prefix = archiveFileName[..^"000.tiger".Length];
                foreach (string part in Directory.EnumerateFiles(FolderPath, prefix + "???.tiger"))
                    File.Copy(part, Path.Combine(FolderPath, OriginalGameArchivePrefix + Path.GetFileName(part)));
            }
        }

        private bool ShouldLoad(string archiveFilePath, bool includeGame, bool includeMods)
        {
            string archiveFileName = Path.GetFileName(archiveFilePath);
            if (archiveFileName.StartsWith(ModArchivePrefix) ? !includeMods : !includeGame)
                return false;

            if (archiveFileName.StartsWith(OriginalGameArchivePrefix) &&
                archiveFileName.Substring(OriginalGameArchivePrefix.Length) != GetActiveFlattenedModArchiveIdentity()?.FileName)
            {
                return false;
            }

            if (GetActiveFlattenedModArchiveIdentity()?.FileName == archiveFileName)
                return false;

            return true;
        }

        private void Load(string archiveFilePath, ArchiveMetaData? metaData)
        {
            Archive archive = Archive.Open(archiveFilePath, metaData, Game);
            var archiveKey = (archive.Id, archive.SubId);
            if (!_archives.ContainsKey(archiveKey))
                _archives.Add(archiveKey, archive);
            else
                _duplicateArchives.Add(archive);
        }

        public Archive CreateFlattenedModArchive(int maxFiles)
        {
            ArchiveIdentity? ident = GetActiveFlattenedModArchiveIdentity();
            if (ident == null)
                throw new InvalidOperationException();

            return Archive.Create(Path.Combine(FolderPath, ident.FileName), ident.Id, 0, null, maxFiles, Game);
        }

        public Dictionary<ulong, Archive> CreateModArchives(string modName, Dictionary<ulong, int> maxFilesByLocale)
        {
            lock (_lock)
            {
                string simplifiedName = Regex.Replace(modName, @"[^-.\w]", "_").ToLower();
                simplifiedName = Regex.Replace(simplifiedName, @"__+", "_").Trim('_');

                int gameId = _archives.Values.Select(a => a.MetaData?.GameId ?? 0).FirstOrDefault(id => id > 0);
                int version = _archives.Values.Max(a => a.MetaData?.Version ?? 0) + 1;
                int id = _archives.Values.Max(a => a.Id) + 1;
                if (Game == CdcGame.Tr2013 && id == Tr2013ResourceCollection.Patch3ArchiveId)
                    id++;
                if ((Game == CdcGame.Tr2013 && id > 127) || (Game == CdcGame.Shadow && id > 255) ||
                    (Game == CdcGame.Rise && id > short.MaxValue))
                    throw new InvalidDataException("Too many active archives for this game's TIGER format");
                // Use the base game's ID (its archive has the lowest ID): directory order is arbitrary
                // outside Windows, and a DLC's ID stops the mod loading when that DLC isn't owned.
                string? steamId = _archives.Values
                                           .OrderBy(a => a.Id)
                                           .SelectMany(a => (IEnumerable<string>?)a.MetaData?.CustomEntries ?? [])
                                           .FirstOrDefault(c => c.StartsWith("steamID:"));

                string nfoFilePath = Path.Combine(FolderPath, $"{ModArchivePrefix}{simplifiedName}.000.000.nfo");
                ArchiveMetaData metaData = ArchiveMetaData.Create(nfoFilePath, gameId, version, id, id);
                if (steamId != null)
                    metaData.CustomEntries.Add(steamId);

                metaData.CustomEntries.Add("mod:" + modName);
                metaData.Save();

                int subId = 0;

                Dictionary<ulong, Archive> archives = new();
                SpecMasksToc toc = new();
                foreach (var localesOfSuffix in maxFilesByLocale.Keys.GroupBy(MakeLocaleSuffix))
                {
                    string archiveFileName = $"{ModArchivePrefix}{simplifiedName}.000{localesOfSuffix.Key}.000.tiger";
                    int maxFiles = localesOfSuffix.Sum(l => maxFilesByLocale[l]);
                    Archive archive = Archive.Create(Path.Combine(FolderPath, archiveFileName), id, subId, metaData, maxFiles, Game);
                    subId++;

                    foreach (ulong locale in localesOfSuffix)
                    {
                        toc.Entries.Add(locale, archiveFileName);
                        archives.Add(locale, archive);
                    }
                }

                if (toc.Entries.Count > 1 && RequiresSpecMaskFiles)
                    toc.Write(SpecMasksToc.GetFilePathForArchive(Path.ChangeExtension(nfoFilePath, ".tiger")));

                return archives;
            }
        }

        public virtual ICollection<ArchiveIdentity> GetAllFlattenedModArchiveIdentities()
        {
            return [];
        }

        public virtual ArchiveIdentity? GetActiveFlattenedModArchiveIdentity()
        {
            return null;
        }

        protected abstract string MakeLocaleSuffix(ulong locale);

        protected abstract bool RequiresSpecMaskFiles { get; }

        public void Add(Archive archive, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken,
                        ResourceUsageCache.ResourceNameMemo? resourceNames = null)
        {
            lock (_lock)
            {
                _archives.Add((archive.Id, archive.SubId), archive);
                UpdateResourceDescriptors(gameResourceUsageCache, progress, cancellationToken, resourceNames);
            }
        }

        public void Enable(int archiveId, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            Enable([archiveId], gameResourceUsageCache, progress, cancellationToken);
        }

        public void Enable(IList<int> archiveIds, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            lock (_lock)
            {
                try
                {
                    progress?.Begin($"Enabling mods...");

                    foreach (int archiveId in archiveIds)
                    {
                        Archive archive = _archives[(archiveId, 0)];
                        if (archive.MetaData == null || archive.MetaData.Enabled)
                            continue;

                        archive.MetaData.Enabled = true;
                    }

                    UpdateResourceDescriptors(gameResourceUsageCache, progress, cancellationToken);
                }
                finally
                {
                    CloseStreams();
                    progress?.End();
                }
            }
        }

        public void Disable(int archiveId, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            Disable([archiveId], gameResourceUsageCache, progress, cancellationToken);
        }

        public void Disable(IList<int> archiveIds, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            lock (_lock)
            {
                Disable(archiveIds, gameResourceUsageCache, progress, $"Disabling mods...", cancellationToken);
            }
        }

        private void Disable(IList<int> archiveIds, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, string statusText, CancellationToken cancellationToken)
        {
            lock (_lock)
            {
                try
                {
                    progress?.Begin(statusText);

                    foreach (int archiveId in archiveIds)
                    {
                        Archive archive = _archives[(archiveId, 0)];
                        if (archive.MetaData == null || !archive.MetaData.Enabled)
                            continue;

                        archive.MetaData.Enabled = false;
                    }

                    UpdateResourceDescriptors(gameResourceUsageCache, progress, cancellationToken);
                }
                finally
                {
                    CloseStreams();
                    progress?.End();
                }
            }
        }

        public void Delete(int archiveId, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            Delete([archiveId], gameResourceUsageCache, progress, cancellationToken);
        }

        public void Delete(IList<int> archiveIds, ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            lock (_lock)
            {
                Disable(archiveIds, gameResourceUsageCache, progress, $"Removing mods...", cancellationToken);

                foreach (Archive archive in _archives.Values.Where(a => archiveIds.Contains(a.Id)).Concat(_duplicateArchives.Where(a => archiveIds.Contains(a.Id))).ToList())
                {
                    archive.Delete();
                    archive.Dispose();
                    if (!_duplicateArchives.Remove(archive))
                        _archives.Remove((archive.Id, archive.SubId));
                }
            }
        }

        private void UpdateResourceDescriptors(ResourceUsageCache gameResourceUsageCache, ITaskProgress? progress, CancellationToken cancellationToken,
                                               ResourceUsageCache.ResourceNameMemo? resourceNames = null)
        {
            List<Archive> sortedArchives = GetSortedArchives();
            int firstModArchiveIdx = sortedArchives.IndexOf(a => a.ModName != null);
            if (firstModArchiveIdx < 0)
                firstModArchiveIdx = sortedArchives.Count;

            _files.Clear();
            foreach (Archive archive in sortedArchives.Take(firstModArchiveIdx))
            {
                foreach (ArchiveFileDescriptor file in archive.Files)
                {
                    _files[file] = file;
                }
            }

            int numTotalFiles = 0;
            foreach (Archive archive in sortedArchives.Skip(firstModArchiveIdx))
            {
                numTotalFiles += archive.Files.Count;
            }

            ResourceUsageCache resourceUsageCache = new(gameResourceUsageCache, resourceNames);

            int numUpdatedFiles = 0;
            HashSet<int> archiveIds = sortedArchives.Select(a => a.Id).ToHashSet();
            Dictionary<ResourceKey, ResourceDescriptor> modResources = new();
            foreach (Archive archive in sortedArchives.Skip(firstModArchiveIdx))
            {
                foreach (ArchiveFileDescriptor file in archive.Files)
                {
                    cancellationToken.ThrowIfCancellationRequested();

                    numUpdatedFiles++;
                    progress?.Report((float)numUpdatedFiles / numTotalFiles);

                    ResourceCollection? collection = archive.GetResourceCollection(file);
                    if (collection == null)
                    {
                        _files[file] = file;
                        continue;
                    }

                    bool changesMade = false;
                    for (int resourceIdx = 0; resourceIdx < collection.Resources.Count; resourceIdx++)
                    {
                        ResourceDescriptor resource = collection.Resources[resourceIdx];
                        if (resource.ArchiveId == archive.Id && resource.ArchiveSubId == archive.SubId)
                        {
                            resourceUsageCache.AddResource(this, collection, resourceIdx);
                            modResources[resource] = resource;
                        }
                        else if (modResources.TryGetValue(resource, out ResourceDescriptor? modResource) &&
                                 (resource.ArchiveId != modResource.ArchiveId || resource.ArchiveSubId != modResource.ArchiveSubId))
                        {
                            collection.Set(resourceIdx, modResource);
                            changesMade = true;
                        }
                        else if (!archiveIds.Contains(resource.ArchiveId))
                        {
                            ResourceDescriptor? gameResource = resourceUsageCache.GetResourceDescriptor(this, resource);
                            if (gameResource == null)
                            {
                                gameResource = new ResourceDescriptor(
                                    resource.Type,
                                    resource.SubType,
                                    resource.Id,
                                    resource.Locale,
                                    sortedArchives[0].Id,
                                    sortedArchives[0].SubId,
                                    0,
                                    0,
                                    0,
                                    0,
                                    0,
                                    0
                                ) { Enabled = false };
                            }
                            collection.Set(resourceIdx, gameResource);
                            changesMade = true;
                        }
                    }

                    if (changesMade)
                    {
                        using Stream collectionStream = archive.OpenFile(file);
                        collection.Write(collectionStream);
                    }

                    _files[file] = file;
                }
            }
        }

        public ArchiveFileDescriptor? GetFile(ArchiveFileKey fileId)
        {
            return GetFile(fileId.NameHash, fileId.Locale);
        }

        public ArchiveFileDescriptor? GetFile(ulong nameHash, ulong locale = 0xFFFFFFFFFFFFFFFF)
        {
            return _files.GetValueOrDefault(new ArchiveFileKey(nameHash, locale));
        }

        public ArchiveFileDescriptor? GetFile(string name, ulong locale = 0xFFFFFFFFFFFFFFFF)
        {
            return GetFile(CdcHash.Calculate(name, Game), locale);
        }

        public ResourceCollection? GetResourceCollection(ArchiveFileDescriptor file)
        {
            return _archives[(file.ArchiveId, file.ArchiveSubId)].GetResourceCollection(file);
        }

        public ResourceCollection? GetResourceCollection(ulong nameHash, ulong locale = 0xFFFFFFFFFFFFFFFF)
        {
            ArchiveFileDescriptor? file = GetFile(nameHash, locale);
            return file != null ? GetResourceCollection(file) : null;
        }

        public ResourceCollection? GetResourceCollection(string name, ulong locale = 0xFFFFFFFFFFFFFFFF)
        {
            ArchiveFileDescriptor? file = GetFile(name, locale);
            return file != null ? GetResourceCollection(file) : null;
        }

        public Stream OpenFile(ArchiveFileDescriptor file)
        {
            return _archives[(file.ArchiveId, file.ArchiveSubId)].OpenFile(file);
        }

        public Stream OpenResource(ResourceDescriptor resource, bool streaming = false)
        {
            return _archives[(resource.ArchiveId, resource.ArchiveSubId)].OpenResource(resource, streaming);
        }

        public Stream? TryOpenResource(ResourceDescriptor resource)
        {
            return _archives.GetValueOrDefault((resource.ArchiveId, resource.ArchiveSubId))?.OpenResource(resource);
        }

        public MemoryStream LoadResource(ResourceDescriptor resource)
        {
            MemoryStream? stream = TryLoadResource(resource);
            if (stream == null)
                throw new FileNotFoundException();

            return stream;
        }

        public MemoryStream? TryLoadResource(ResourceDescriptor resource)
        {
            using Stream? readStream = TryOpenResource(resource);
            if (readStream == null)
                return null;

            MemoryStream memStream = new();
            readStream.CopyTo(memStream);
            memStream.Position = 0;
            return memStream;
        }

        public virtual List<Archive> GetSortedArchives()
        {
            List<Archive> sortedArchives = _archives.Values.Where(a => a.MetaData?.Enabled ?? false).ToList();
            sortedArchives.Sort(CompareArchivePriority);
            return sortedArchives;
        }

        private static int CompareArchivePriority(Archive a, Archive b)
        {
            if (a.MetaData == null || b.MetaData == null)
                return 0;

            int comparison = a.MetaData.Version.CompareTo(b.MetaData.Version);
            if (comparison != 0)
                return comparison;

            comparison = b.MetaData.Required.CompareTo(a.MetaData.Required);
            if (comparison != 0)
                return comparison;

            comparison = a.MetaData.PackageId.CompareTo(b.MetaData.PackageId);
            if (comparison != 0)
                return comparison;

            comparison = a.MetaData.Chunk.CompareTo(b.MetaData.Chunk);
            if (comparison != 0)
                return comparison;

            return a.SubId.CompareTo(b.SubId);
        }

        public void CloseStreams()
        {
            foreach (Archive archive in _archives.Values.Concat(_duplicateArchives))
            {
                archive.CloseStreams();
            }
        }

        public void Dispose()
        {
            foreach (Archive archive in _archives.Values.Concat(_duplicateArchives))
            {
                archive.Dispose();
            }
            _archives.Clear();
            _duplicateArchives.Clear();
        }
    }
}
