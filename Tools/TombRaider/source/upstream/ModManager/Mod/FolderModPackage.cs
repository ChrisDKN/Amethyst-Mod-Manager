using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using TrRebootTools.Shared.Cdc;
using TrRebootTools.Shared.Util;
using System.Text.RegularExpressions;
using TrRebootTools.Shared;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace TrRebootTools.ModManager.Mod
{
    internal class FolderModPackage : ModPackage
    {
        private const string VariationDescriptionFileName = "variation.txt";
        private const string VariationImageFileName = "variation.png";

        private readonly string _folderPath;
        private readonly bool _checkForDuplicates;
        private readonly ArchiveSet _archiveSet;
        private readonly Dictionary<ulong, ulong?> _gameFileLocales = new();
        private readonly ResourceUsageCache _resourceUsageCache;
        private readonly Dictionary<ArchiveFileKey, string> _files = new();
        private readonly Dictionary<ResourceKey, string> _physicalResources = new();
        private readonly Dictionary<ResourceKey, MemoryStream> _virtualResources = new();
        private readonly Dictionary<ResourceKey, List<string>>? _duplicateResources;
        private readonly Dictionary<ArchiveFileKey, List<string>>? _duplicateFiles;

        public FolderModPackage(string folderPath, bool checkForDuplicates, ArchiveSet archiveSet, ResourceUsageCache resourceUsageCache)
            : this(Path.GetFileName(folderPath), folderPath, checkForDuplicates, archiveSet, resourceUsageCache)
        {
        }

        public FolderModPackage(string name, string folderPath, bool checkForDuplicates, ArchiveSet archiveSet, ResourceUsageCache resourceUsageCache, bool collectDuplicateResources = false)
        {
            Name = name;
            _folderPath = folderPath;
            _checkForDuplicates = checkForDuplicates;
            _archiveSet = archiveSet;
            _resourceUsageCache = resourceUsageCache;
            if (collectDuplicateResources)
            {
                _duplicateResources = new();
                _duplicateFiles = new();
            }
            foreach (ArchiveFileKey fileKey in archiveSet.Files)
            {
                if (fileKey.Locale != 0xFFFFFFFFFFFFFFFF)
                    _gameFileLocales[fileKey.NameHash] = !_gameFileLocales.ContainsKey(fileKey.NameHash) ? fileKey.Locale : null;
            }

            ScanFolder(_folderPath, _folderPath);
            AddVirtualResources(_virtualResources, _physicalResources, _files, _archiveSet, _resourceUsageCache);
        }

        public override string Name
        {
            get;
        }

        public override IEnumerable<ArchiveFileKey> Files => _files.Keys;

        public override Stream? OpenFile(ArchiveFileKey fileKey)
        {
            return OpenFile(_files, fileKey, _archiveSet);
        }

        public override IEnumerable<ResourceKey> Resources => _physicalResources.Keys.Concat(_virtualResources.Keys);

        public override Stream? OpenResource(ResourceKey resourceKey)
        {
            return OpenResource(_physicalResources, _virtualResources, resourceKey, _archiveSet, _resourceUsageCache);
        }

        public IEnumerable<(string Path, ResourceKey Key, bool Conflict)> ResourceClaims()
        {
            foreach (var pair in _physicalResources)
            {
                if (_duplicateResources != null && _duplicateResources.TryGetValue(pair.Key, out var paths) &&
                    paths.Any(path => path != pair.Value && !ResourcesAreIdentical(pair.Value, path)))
                {
                    foreach (string path in paths)
                        yield return (path, pair.Key, true);
                }
                else
                    yield return (pair.Value, pair.Key, false);
            }
            foreach (var file in _files.Where(p => Path.GetExtension(p.Value) == ".wem"))
            {
                if (!int.TryParse(Path.GetFileNameWithoutExtension(file.Value), out int soundId))
                    continue;
                foreach (var usage in _resourceUsageCache.GetWwiseSoundUsages(soundId))
                {
                    var key = new ResourceKey(ResourceType.SoundBank, 0, usage.BankResourceId, usage.BankResourceLocale);
                    if (usage.Type == WwiseSoundBankItemReferenceType.DataIndex && _virtualResources.ContainsKey(key))
                        yield return (file.Value, key, false);
                }
            }
        }

        public IEnumerable<(string Path, ArchiveFileKey Key, bool Conflict)> FileClaims()
        {
            foreach (var pair in _files)
            {
                if (_duplicateFiles != null && _duplicateFiles.TryGetValue(pair.Key, out var paths) &&
                    paths.Any(path => path != pair.Value && !ResourcesAreIdentical(pair.Value, path)))
                {
                    foreach (string path in paths)
                        yield return (path, pair.Key, true);
                }
                else
                    yield return (pair.Value, pair.Key, false);
            }
        }

        private void ScanFolder(string baseFolderPath, string folderPath)
        {
            AddFilesAndResourcesFromFolder(baseFolderPath, folderPath, _files, _physicalResources, false, _checkForDuplicates, _gameFileLocales, _resourceUsageCache, _archiveSet.Game, _duplicateResources, _duplicateFiles);

            foreach (string subFolderPath in Directory.EnumerateDirectories(folderPath))
            {
                if (File.Exists(Path.Combine(subFolderPath, VariationDescriptionFileName)) ||
                    File.Exists(Path.Combine(subFolderPath, VariationImageFileName)))
                {
                    Variations.Add(new FolderModVariation(subFolderPath, _archiveSet, _checkForDuplicates, _resourceUsageCache, _gameFileLocales));
                }
                else
                {
                    ScanFolder(baseFolderPath, subFolderPath);
                }
            }
        }

        private static void AddFilesAndResourcesFromFolder(
            string baseFolderPath,
            string folderPath,
            Dictionary<ArchiveFileKey, string> files,
            Dictionary<ResourceKey, string> resources,
            bool recursive,
            bool checkForDuplicates,
            Dictionary<ulong, ulong?> gameFileLocales,
            ResourceUsageCache usageCache,
            CdcGame game,
            Dictionary<ResourceKey, List<string>>? duplicateResources = null,
            Dictionary<ArchiveFileKey, List<string>>? duplicateFiles = null)
        {
            if (!baseFolderPath.EndsWith(Path.DirectorySeparatorChar))
                baseFolderPath += Path.DirectorySeparatorChar;

            foreach (string filePath in Directory.EnumerateFiles(folderPath, "*", recursive ? SearchOption.AllDirectories : SearchOption.TopDirectoryOnly))
            {
                if (TryGetResourceKey(baseFolderPath, filePath, out ResourceKey resourceKey, usageCache, game))
                {
                    if (checkForDuplicates && resources.TryGetValue(resourceKey, out string? existingFilePath))
                    {
                        if (duplicateResources != null)
                        {
                            if (!duplicateResources.TryGetValue(resourceKey, out var paths))
                                duplicateResources[resourceKey] = paths = [existingFilePath];
                            paths.Add(filePath);
                        }
                        else if (!ResourcesAreIdentical(existingFilePath, filePath))
                            throw new InvalidDataException($"The mod contains different replacements for the same resource:\r\n{existingFilePath.Substring(baseFolderPath.Length)}\r\n{filePath.Substring(baseFolderPath.Length)}");
                        if (StringComparer.Ordinal.Compare(existingFilePath, filePath) <= 0)
                            continue;
                    }

                    resources[resourceKey] = filePath;
                    continue;
                }

                string extension = Path.GetExtension(filePath).ToLowerInvariant();
                if (extension is ".txt" or ".png" or ".drm" or ".tmp")
                    continue;

                string filePathToHash = filePath.Substring(baseFolderPath.Length);
                ulong? locale = CdcGameInfo.Get(game).LanguageCodeToLocale(Path.GetFileNameWithoutExtension(filePathToHash));
                if (locale != null)
                    filePathToHash = Path.GetDirectoryName(filePathToHash)!;

                if (Path.GetExtension(filePathToHash) == ".ips32")
                    filePathToHash = filePathToHash.Substring(0, filePathToHash.Length - 6);

                ulong nameHash = CdcHash.Calculate(filePathToHash, game, true);
                locale ??= gameFileLocales.GetValueOrDefault(nameHash);
                var fileKey = new ArchiveFileKey(nameHash, locale ?? 0xFFFFFFFFFFFFFFFF);
                if (checkForDuplicates && files.TryGetValue(fileKey, out string? duplicate))
                {
                    if (duplicateFiles != null)
                    {
                        if (!duplicateFiles.TryGetValue(fileKey, out var paths))
                            duplicateFiles[fileKey] = paths = [duplicate];
                        paths.Add(filePath);
                    }
                    else if (!ResourcesAreIdentical(duplicate, filePath))
                        throw new InvalidDataException($"The mod contains different replacements for the same game file:\r\n{duplicate.Substring(baseFolderPath.Length)}\r\n{filePath.Substring(baseFolderPath.Length)}");
                    if (StringComparer.Ordinal.Compare(duplicate, filePath) <= 0)
                        continue;
                }
                files[fileKey] = filePath;
            }
        }

        private static bool ResourcesAreIdentical(string firstPath, string secondPath)
        {
            if (!StringComparer.OrdinalIgnoreCase.Equals(Path.GetExtension(firstPath), Path.GetExtension(secondPath)))
                return false;
            using Stream first = File.OpenRead(firstPath);
            using Stream second = File.OpenRead(secondPath);
            return first.Length == second.Length && SHA256.HashData(first).SequenceEqual(SHA256.HashData(second));
        }

        private static bool TryGetResourceKey(string baseFolderPath, string filePath, out ResourceKey resourceKey, ResourceUsageCache usageCache, CdcGame game)
        {
            return ResourceNaming.TryGetResourceKey(filePath, out resourceKey, game) ||
                   TryGetResourceKeyByOriginalFilePath(filePath, out resourceKey, usageCache, game) ||
                   TryGetResourceKeyFromRefIndex(baseFolderPath, filePath, out resourceKey, game);
        }

        private static bool TryGetResourceKeyByOriginalFilePath(string filePath, out ResourceKey resourceKey, ResourceUsageCache usageCache, CdcGame game)
        {
            (ResourceType type, _) = ResourceNaming.GetType(filePath, game);
            if (type == ResourceType.Unknown)
            {
                resourceKey = new();
                return false;
            }

            using Stream stream = File.OpenRead(filePath);
            string? origFilePath = ResourceNaming.ReadOriginalFilePath(stream, type, game);
            if (origFilePath == null)
            {
                resourceKey = new();
                return false;
            }

            if (!usageCache.TryGetResourceKeyByOriginalFilePath(origFilePath, out resourceKey))
                return false;

            ulong locale = resourceKey.Locale;
            if (Path.GetExtension(filePath) == Path.GetExtension(Path.GetDirectoryName(filePath)))
            {
                ulong? newLocale = CdcGameInfo.Get(game).LanguageCodeToLocale(Path.GetFileNameWithoutExtension(filePath));
                if (newLocale != null)
                    locale = newLocale.Value;
            }
            resourceKey = new(resourceKey.Type, resourceKey.SubType, resourceKey.Id, locale);
            return true;
        }

        private static bool TryGetResourceKeyFromRefIndex(string baseFolderPath, string resourceFilePath, out ResourceKey resourceKey, CdcGame game)
        {
            Match match = Regex.Match(Path.GetFileNameWithoutExtension(resourceFilePath), @"^(?:Section|Replace)\s+(\d+)$");
            if (!match.Success)
            {
                resourceKey = new();
                return false;
            }

            string? collectionFilePath = null;
            string folderPath = resourceFilePath;
            do
            {
                folderPath = Path.GetDirectoryName(folderPath)!;
                collectionFilePath = Directory.EnumerateFiles(folderPath, "*.drm").FirstOrDefault();
                if (collectionFilePath != null)
                    break;
            } while (folderPath.TrimEnd(Path.DirectorySeparatorChar) != baseFolderPath.TrimEnd(Path.DirectorySeparatorChar));

            if (collectionFilePath == null)
            {
                resourceKey = new();
                return false;
            }

            using Stream stream = File.OpenRead(collectionFilePath);
            ResourceCollection collection = ResourceCollection.Open(0, 0, stream, game);
            resourceKey = collection.Resources[int.Parse(match.Groups[1].Value) - 1];
            return true;
        }

        private static void AddVirtualResources(
            Dictionary<ResourceKey, MemoryStream> virtualResources,
            Dictionary<ResourceKey, string> physicalResources,
            Dictionary<ArchiveFileKey, string> files,
            ArchiveSet archiveSet,
            ResourceUsageCache resourceUsageCache)
        {
            Dictionary<ResourceKey, WwiseSoundBank> virtualSoundBanks = new();
            foreach ((ArchiveFileKey wemFileKey, string wemFilePath) in files.Where(p => Path.GetExtension(p.Value) == ".wem"))
            {
                if (!int.TryParse(Path.GetFileNameWithoutExtension(wemFilePath), out int soundId))
                    continue;

                ArchiveFileDescriptor? file = archiveSet.GetFile(wemFileKey);
                if (file == null)
                    throw new Exception($"{Path.GetFileName(wemFilePath)} in the mod was not found in the game's original files; incorrect subfolder?");

                foreach (WwiseSoundBankItemReference soundUsage in resourceUsageCache.GetWwiseSoundUsages(soundId))
                {
                    if (soundUsage.Type != WwiseSoundBankItemReferenceType.DataIndex)
                        continue;

                    ResourceKey bankResourceKey = new(ResourceType.SoundBank, 0, soundUsage.BankResourceId, soundUsage.BankResourceLocale);
                    if (physicalResources.ContainsKey(bankResourceKey))
                        continue;

                    WwiseSoundBank? bank = virtualSoundBanks.GetValueOrDefault(bankResourceKey);
                    if (bank == null)
                    {
                        ResourceDescriptor? bankResource = resourceUsageCache.GetResourceDescriptor(archiveSet, bankResourceKey);
                        if (bankResource == null)
                            continue;

                        using (Stream stream = archiveSet.OpenResource(bankResource))
                        {
                            bank = new WwiseSoundBank(stream);
                        }
                        virtualSoundBanks.Add(bankResourceKey, bank);
                    }

                    if (bank.EmbeddedSounds.GetValueOrDefault(soundId).Count == file.Length)
                    {
                        using (Stream stream = OpenFile(files, wemFileKey, archiveSet)!)
                        {
                            bank.EmbeddedSounds[soundId] = stream.GetContent();
                        }
                    }
                    else
                    {
                        bank.EmbeddedSounds.Remove(soundId);
                    }
                }
            }

            foreach ((ResourceKey bankResourceKey, WwiseSoundBank bank) in virtualSoundBanks)
            {
                MemoryStream stream = new MemoryStream();
                bank.Write(stream);
                stream.Position = 0;
                virtualResources.Add(bankResourceKey, stream);
            }
        }

        private static Stream? OpenFile(Dictionary<ArchiveFileKey, string> files, ArchiveFileKey fileKey, ArchiveSet archiveSet)
        {
            string? filePath = files.GetValueOrDefault(fileKey);
            if (filePath == null)
                return null;

            Stream fileStream = File.OpenRead(filePath);
            Stream? resultStream = null;

            try
            {
                if (filePath.EndsWith(".json") && Path.GetFileName(Path.GetDirectoryName(filePath)) == "locals.bin")
                    resultStream = GetPatchedLocalsBin(fileStream, fileKey, archiveSet);
                else if (filePath.EndsWith(".wem"))
                    resultStream = GetPatchedSound(filePath, fileStream, fileKey, archiveSet);
                else if (filePath.EndsWith(".ips32"))
                    resultStream = GetIps32PatchedStream(fileStream, fileKey, archiveSet);
                else
                    resultStream = fileStream;
            }
            finally
            {
                if (resultStream != fileStream)
                    fileStream.Close();
            }

            return resultStream;
        }

        private static Stream GetPatchedLocalsBin(Stream jsonStream, ArchiveFileKey fileKey, ArchiveSet archiveSet)
        {
            ArchiveFileDescriptor? file = archiveSet.GetFile(fileKey);
            if (file == null)
                throw new Exception($"File {fileKey} not found for locals.bin");

            LocalsBin locals;
            using (Stream origStream = archiveSet.OpenFile(file))
            {
                locals = LocalsBin.Open(origStream, archiveSet.Game);
            }

            JsonDocument json;
            try
            {
                json = JsonDocument.Parse(jsonStream);
            }
            catch (Exception ex)
            {
                throw new Exception("Failed to parse JSON file for locals.bin:\r\n" + ex.Message);
            }

            foreach (JsonProperty entry in json.RootElement.EnumerateObject())
            {
                string? value = entry.Value.GetString();
                if (value != null)
                    locals.Strings[entry.Name] = value;
            }

            MemoryStream patchedStream = new();
            locals.Write(patchedStream);
            patchedStream.Position = 0;
            return patchedStream;
        }

        private static Stream GetPatchedSound(string modSoundFilePath, Stream modSoundFileStream, ArchiveFileKey fileKey, ArchiveSet archiveSet)
        {
            if (modSoundFileStream.Length == 0)
                return modSoundFileStream;

            WwiseSound modSound = new WwiseSound(modSoundFileStream, modSoundFilePath);
            modSoundFileStream.Position = 0;

            if (modSound.Chunks.OfType<WwiseSound.CueChunk>().Any())
                return modSoundFileStream;

            ArchiveFileDescriptor? file = archiveSet.GetFile(fileKey);
            if (file == null)
                return modSoundFileStream;

            WwiseSound origSound;
            using (Stream origSoundStream = archiveSet.OpenFile(file))
            {
                origSound = new WwiseSound(origSoundStream, "Vanilla " + Path.GetFileName(modSoundFilePath));
            }

            int modSampleFreq = modSound.Format.SampleFrequency;
            int origSampleFreq = origSound.Format.SampleFrequency;

            int chunkInsertIdx = modSound.Chunks.IndexOf(c => c is WwiseSound.FormatChunk) + 1;
            foreach (WwiseSound.Chunk origChunk in origSound.Chunks)
            {
                if (origChunk is WwiseSound.CueChunk origCueChunk && modSampleFreq != origSampleFreq)
                {
                    for (int i = 0; i < origCueChunk.Points.Count; i++)
                    {
                        WwiseSound.CuePoint point = origCueChunk.Points[i];
                        point.Position = (int)((long)point.Position * modSampleFreq / origSampleFreq);
                        origCueChunk.Points[i] = point;
                    }
                }

                if (origChunk is WwiseSound.CueChunk or WwiseSound.ListChunk)
                    modSound.Chunks.Insert(chunkInsertIdx++, origChunk);
            }

            MemoryStream modSoundMemStream = new();
            modSound.Write(modSoundMemStream);
            modSoundMemStream.Position = 0;
            return modSoundMemStream;
        }

        private static Stream GetIps32PatchedStream(Stream ipsStream, ArchiveFileKey fileKey, ArchiveSet archiveSet)
        {
            ArchiveFileDescriptor? file = archiveSet.GetFile(fileKey);
            if (file == null)
                throw new Exception($"File {fileKey} not found for IPS32 patching");

            using Stream fileStream = archiveSet.OpenFile(file);
            byte[] data = new byte[fileStream.Length];
            fileStream.Read(data, 0, data.Length);

            Ips32Patch patch = new(ipsStream);
            patch.Apply(data);

            return new MemoryStream(data);
        }

        private static Stream? OpenResource(
            Dictionary<ResourceKey, string> physicalResources,
            Dictionary<ResourceKey, MemoryStream> virtualResources,
            ResourceKey resourceKey,
            ArchiveSet archiveSet,
            ResourceUsageCache resourceUsageCache)
        {
            Stream? virtualStream = virtualResources.GetValueOrDefault(resourceKey);
            if (virtualStream != null)
                return virtualStream;

            string? filePath = physicalResources.GetValueOrDefault(resourceKey);
            if (filePath == null)
                return null;

            Stream stream = File.OpenRead(filePath);
            string extension = Path.GetExtension(filePath).ToLowerInvariant();
            switch (resourceKey.Type)
            {
                case ResourceType.Texture when extension.Equals(".dds", StringComparison.InvariantCultureIgnoreCase):
                    try
                    {
                        return ConvertTexture(stream, resourceKey, archiveSet, resourceUsageCache);
                    }
                    finally
                    {
                        stream.Close();
                    }

                case ResourceType.SoundBank when extension.Equals(".bnk", StringComparison.InvariantCultureIgnoreCase):
                    try
                    {
                        return ConvertSoundBank(stream);
                    }
                    finally
                    {
                        stream.Close();
                    }

                default:
                    return stream;
            }
        }

        private static Stream ConvertTexture(Stream ddsStream, ResourceKey resourceKey, ArchiveSet archiveSet, ResourceUsageCache resourceUsageCache)
        {
            CdcTexture texture = CdcTexture.ReadFromDds(ddsStream, archiveSet.Game);

            uint originalFormat = GetOriginalTextureFormat(resourceKey, archiveSet, resourceUsageCache);
            if (CdcTexture.IsSrgbFormat(originalFormat))
                texture.Header.Format = CdcTexture.MapRegularFormatToSrgb(texture.Header.Format);

            Stream textureStream = new MemoryStream();
            texture.Write(textureStream);
            textureStream.Position = 0;
            return textureStream;
        }

        private static Stream ConvertSoundBank(Stream bnkStream)
        {
            MemoryStream dtpStream = new MemoryStream(8 + (int)bnkStream.Length);

            BinaryWriter writer = new(dtpStream);
            writer.Write(0);
            writer.Write((int)bnkStream.Length);
            bnkStream.CopyTo(dtpStream);

            BinaryReader reader = new(dtpStream);
            dtpStream.Position = 0x14;
            uint soundBankId = reader.ReadUInt32();
            dtpStream.Position = 0;
            writer.Write(soundBankId);

            dtpStream.Position = 0;
            return dtpStream;
        }

        private static uint GetOriginalTextureFormat(ResourceKey resourceKey, ArchiveSet archiveSet, ResourceUsageCache resourceUsageCache)
        {
            ResourceDescriptor? resource = resourceUsageCache.GetResourceDescriptor(archiveSet, resourceKey);
            if (resource == null)
                return 0;

            using Stream origTextureStream = archiveSet.OpenResource(resource);
            BinaryReader reader = new BinaryReader(origTextureStream);
            CdcTexture.CdcTextureHeader header = reader.ReadStruct<CdcTexture.CdcTextureHeader>();
            return header.Format;
        }

        private class FolderModVariation : ModVariation
        {
            private readonly ArchiveSet _archiveSet;
            private readonly ResourceUsageCache _resourceUsageCache;
            private readonly Dictionary<ArchiveFileKey, string> _files = new();
            private readonly Dictionary<ResourceKey, string> _physicalResources = new();
            private readonly Dictionary<ResourceKey, MemoryStream> _virtualResources = new();

            public FolderModVariation(string folderPath, ArchiveSet archiveSet, bool checkForDuplicates, ResourceUsageCache resourceUsageCache, Dictionary<ulong, ulong?> gameFileLocales)
                : base(Path.GetFileName(folderPath), GetDescription(folderPath), GetImage(folderPath))
            {
                FolderPath = folderPath;
                _archiveSet = archiveSet;
                _resourceUsageCache = resourceUsageCache;
                AddFilesAndResourcesFromFolder(FolderPath, FolderPath, _files, _physicalResources, true, checkForDuplicates, gameFileLocales, _resourceUsageCache, _archiveSet.Game);
                AddVirtualResources(_virtualResources, _physicalResources, _files, _archiveSet, _resourceUsageCache);
            }

            public string FolderPath
            {
                get;
            }

            private static string? GetDescription(string folderPath)
            {
                string filePath = Path.Combine(folderPath, VariationDescriptionFileName);
                return File.Exists(filePath) ? File.ReadAllText(filePath) : null;
            }

            private static string? GetImage(string folderPath)
            {
                string filePath = Path.Combine(folderPath, VariationImageFileName);
                return File.Exists(filePath) ? filePath : null;
            }

            public override IEnumerable<ArchiveFileKey> Files => _files.Keys;

            public override Stream? OpenFile(ArchiveFileKey fileKey)
            {
                return FolderModPackage.OpenFile(_files, fileKey, _archiveSet);
            }

            public override IEnumerable<ResourceKey> Resources => _physicalResources.Keys.Concat(_virtualResources.Keys);

            public override Stream? OpenResource(ResourceKey resourceKey)
            {
                return FolderModPackage.OpenResource(_physicalResources, _virtualResources, resourceKey, _archiveSet, _resourceUsageCache);
            }
        }
    }
}
