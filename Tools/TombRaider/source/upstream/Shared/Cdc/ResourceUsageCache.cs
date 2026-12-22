using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Threading;
using TrRebootTools.Shared.Util;

namespace TrRebootTools.Shared.Cdc
{
    public class ResourceUsageCache
    {
        private const string FileName = "resourceusage.bin";
        private const int Version = 9;

        private readonly ResourceUsageCache? _baseCache;
        private readonly ResourceNameMemo? _resourceNames;
        private Dictionary<ResourceKey, Dictionary<ArchiveFileKey, int>> _resourceUsages = new();
        private readonly Dictionary<(ResourceType, int), List<ulong>> _resourceLocales = new();
        private readonly Dictionary<string, ResourceKey> _resourceKeysByOriginalFilePath = new();
        private readonly Dictionary<int, HashSet<WwiseSoundBankItemReference>> _wwiseSoundUsages = new();

        public ResourceUsageCache()
        {
        }

        public ResourceUsageCache(ResourceUsageCache baseCache, ResourceNameMemo? resourceNames = null)
        {
            _baseCache = baseCache;
            _resourceNames = resourceNames;
        }

        public sealed class ResourceNameMemo
        {
            private readonly Dictionary<(string Archive, ResourceType Type, ResourceDescriptor Blob, uint? RefSize, uint BodySize), string?> _names = new();

            public string? Read(ArchiveSet archiveSet, ResourceCollection collection, ResourceDescriptor resource)
            {
                bool supportedType = archiveSet.Game switch
                {
                    CdcGame.Rise => resource.Type is ResourceType.Material or ResourceType.Model or ResourceType.SoundBank or ResourceType.Texture,
                    CdcGame.Tr2013 => resource.Type == ResourceType.SoundBank,
                    _ => false,
                };
                if (!supportedType)
                    return ResourceNaming.ReadOriginalFilePath(archiveSet, collection, resource);

                Archive? archive = archiveSet.GetArchive(resource.ArchiveId, resource.ArchiveSubId);
                if (archive == null)
                    return ResourceNaming.ReadOriginalFilePath(archiveSet, collection, resource);

                var key = (archive.BaseFilePath, resource.Type, resource, resource.RefDefinitionsSize, resource.BodySize);
                if (!_names.TryGetValue(key, out string? path))
                {
                    path = ResourceNaming.ReadOriginalFilePath(archiveSet, collection, resource);
                    _names[key] = path;
                }
                return path;
            }
        }

        public void AddArchiveSet(ArchiveSet archiveSet, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            try
            {
                progress?.Begin("Creating resource usage cache...");
                AddFiles(archiveSet.Files, archiveSet, progress, cancellationToken);
            }
            finally
            {
                progress?.End();
            }
        }

        public void AddArchives(IEnumerable<Archive> archives, ArchiveSet archiveSet)
        {
            foreach (Archive archive in archives)
            {
                AddArchive(archive, archiveSet);
            }
        }

        public void AddArchive(Archive archive, ArchiveSet archiveSet)
        {
            AddFiles(archive.Files, archiveSet, null, CancellationToken.None);
        }

        private void AddFiles(IEnumerable<ArchiveFileDescriptor> files, ArchiveSet archiveSet, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            List<ArchiveFileDescriptor> collectionFiles = files.Where(f => CdcHash.Lookup(f.NameHash, archiveSet.Game)?.EndsWith(".drm") ?? false).ToList();
            int collectionIdx = 0;
            foreach (ArchiveFileDescriptor collectionFile in collectionFiles)
            {
                cancellationToken.ThrowIfCancellationRequested();

                ResourceCollection? collection = archiveSet.GetResourceCollection(collectionFile);
                if (collection != null)
                    AddResourceCollection(archiveSet, collection);

                collectionIdx++;
                progress?.Report((float)collectionIdx / collectionFiles.Count);
            }
        }

        public void AddResourceCollection(ArchiveSet archiveSet, ResourceCollection collection)
        {
            ArchiveFileKey fileKey = new ArchiveFileKey(collection.NameHash, collection.Locale);
            foreach (ResourceDescriptor resource in collection.Resources)
            {
                _resourceUsages.GetValueOrDefault(resource)?.Remove(fileKey);
            }

            ulong localePlatformMask = CdcGameInfo.Get(collection.Game).LocalePlatformMask;
            bool parseWwiseSoundBanks = CdcGameInfo.Get(collection.Game).UsesWwise;
            for (int i = 0; i < collection.Resources.Count; i++)
            {
                ResourceDescriptor resource = collection.Resources[i];
                if ((resource.Locale & localePlatformMask) != localePlatformMask)
                    continue;

                AddResource(archiveSet, collection, i);
                if (resource.Type == ResourceType.SoundBank && parseWwiseSoundBanks)
                    AddWwiseSoundBank(archiveSet, resource);
            }
        }

        public void AddResource(ArchiveSet archiveSet, ResourceCollection collection, int resourceIdx)
        {
            ResourceDescriptor resource = collection.Resources[resourceIdx];
            if (!_resourceUsages.ContainsKey(resource))
            {
                string? originalFilePath = _resourceNames != null
                    ? _resourceNames.Read(archiveSet, collection, resource)
                    : ResourceNaming.ReadOriginalFilePath(archiveSet, collection, resource);
                if (originalFilePath != null)
                    _resourceKeysByOriginalFilePath[originalFilePath] = resource;
            }

            Dictionary<ArchiveFileKey, int> usages = _resourceUsages.GetOrAdd(resource, () => []);

            ArchiveFileKey collectionKey = new(collection.NameHash, collection.Locale);
            if (collection.Locale == 0xFFFFFFFFFFFFFFFF)
            {
                if (!usages.ContainsKey(collectionKey))
                {
                    foreach (ArchiveFileKey localeSpecificCollectionKey in usages.Keys.Where(c => c.NameHash == collection.NameHash).ToList())
                    {
                        usages.Remove(localeSpecificCollectionKey);
                    }
                }
            }
            else
            {
                if (usages.ContainsKey(new ArchiveFileKey(collection.NameHash, 0xFFFFFFFFFFFFFFFF)))
                    return;
            }

            usages[collectionKey] = resourceIdx;

            if (resource.Locale != 0xFFFFFFFFFFFFFFFF)
            {
                List<ulong> locales = _resourceLocales.GetOrAdd((resource.Type, resource.Id), () => []);
                if (!locales.Contains(resource.Locale))
                    locales.Add(resource.Locale);
            }
        }

        private void AddWwiseSoundBank(ArchiveSet archiveSet, ResourceDescriptor resource)
        {
            WwiseSoundBank bank;
            using (Stream stream = archiveSet.OpenResource(resource))
            {
                bank = new WwiseSoundBank(stream);
            }

            int index = 0;
            foreach (int soundId in bank.EmbeddedSounds.Keys)
            {
                _wwiseSoundUsages.GetOrAdd(soundId, () => [])
                                 .Add(new WwiseSoundBankItemReference(resource.Id, resource.Locale, WwiseSoundBankItemReferenceType.DataIndex, index++));
            }

            index = 0;
            foreach (int soundId in bank.ReferencedSoundIds)
            {
                _wwiseSoundUsages.GetOrAdd(soundId, () => [])
                                 .Add(new WwiseSoundBankItemReference(resource.Id, resource.Locale, WwiseSoundBankItemReferenceType.Event, index++));
            }
        }

        public bool TryGetResourceKeyByOriginalFilePath(string filePath, out ResourceKey resourceKey)
        {
            return _resourceKeysByOriginalFilePath.TryGetValue(filePath, out resourceKey) ||
                   (_baseCache?.TryGetResourceKeyByOriginalFilePath(filePath, out resourceKey) ?? false);
        }

        public IReadOnlyCollection<ulong>? GetResourceLocales(ResourceType type, int id)
        {
            List<ulong>? myLocales = _resourceLocales.GetValueOrDefault((type, id));
            List<ulong>? baseLocales = _baseCache?._resourceLocales.GetValueOrDefault((type, id));
            if (myLocales != null && baseLocales != null)
                return myLocales.Union(baseLocales).ToList();

            return myLocales ?? baseLocales;
        }

        public IEnumerable<ResourceCollectionItemReference> GetResourceUsages(ArchiveSet archiveSet, ResourceType resourceType, int resourceId)
        {
            IReadOnlyCollection<ulong>? locales = GetResourceLocales(resourceType, resourceId);
            if (locales == null)
                return GetResourceUsages(archiveSet, new ResourceKey(resourceType, resourceId));

            return locales.SelectMany(l => GetResourceUsages(archiveSet, new ResourceKey(resourceType, 0, resourceId, l)));
        }

        public IEnumerable<ResourceCollectionItemReference> GetResourceUsages(ArchiveSet archiveSet, ResourceKey resourceKey)
        {
            IEnumerable<ResourceCollectionItemReference>? baseUsages = _baseCache?.GetResourceUsages(archiveSet, resourceKey);
            Dictionary<ArchiveFileKey, int>? usages = _resourceUsages.GetValueOrDefault(resourceKey);

            if (baseUsages != null)
            {
                foreach (ResourceCollectionItemReference baseUsage in baseUsages)
                {
                    if (usages != null)
                    {
                        if (usages.ContainsKey(new ArchiveFileKey(baseUsage.CollectionReference.NameHash, baseUsage.CollectionReference.Locale)))
                            continue;

                        if (baseUsage.CollectionReference.Locale != 0xFFFFFFFFFFFFFFFF &&
                            usages.ContainsKey(new ArchiveFileKey(baseUsage.CollectionReference.NameHash, 0xFFFFFFFFFFFFFFFF)))
                            continue;
                    }

                    yield return baseUsage;
                }
            }

            if (usages != null)
            {
                foreach ((ArchiveFileKey collectionKey, int resourceIdx) in usages)
                {
                    ArchiveFileDescriptor? collectionFile = archiveSet.GetFile(collectionKey.NameHash, collectionKey.Locale);
                    if (collectionFile != null)
                        yield return new ResourceCollectionItemReference(collectionFile, resourceIdx);
                }
            }
        }

        public ResourceDescriptor? GetResourceDescriptor(ArchiveSet archiveSet, ResourceKey resourceKey)
        {
            ResourceCollectionItemReference? collectionItem = GetResourceUsages(archiveSet, resourceKey).FirstOrDefault();
            if (collectionItem == null)
                return null;

            ResourceCollection? collection = archiveSet.GetResourceCollection(collectionItem.CollectionReference);
            return collection?.Resources[collectionItem.ResourceIndex];
        }

        public IEnumerable<int> WwiseSoundIds => _wwiseSoundUsages.Keys;

        public IEnumerable<WwiseSoundBankItemReference> GetWwiseSoundUsages(int soundId)
        {
            var local = _wwiseSoundUsages.GetValueOrDefault(soundId) ?? Enumerable.Empty<WwiseSoundBankItemReference>();
            return _baseCache == null ? local : local.Union(_baseCache.GetWwiseSoundUsages(soundId));
        }

        public bool Load(string archiveFolderPath)
        {
            string filePath = Path.Combine(archiveFolderPath, FileName);
            if (!File.Exists(filePath))
                return false;

            Stream stream = new MemoryStream(File.ReadAllBytes(filePath));
            BinaryReader reader = new(stream);
            int version = reader.ReadInt32();
            if (version != Version)
                return false;

            ReadResourceUsages(reader);
            ReadOriginalResourceFilePaths(reader);
            ReadSoundUsages(reader);
            return true;
        }

        private void ReadResourceUsages(BinaryReader reader)
        {
            int numResources = reader.ReadInt32();
            _resourceUsages = new(numResources);
            for (int i = 0; i < numResources; i++)
            {
                ResourceType type = (ResourceType)reader.ReadByte();
                int id = reader.ReadInt32();
                ulong locale = ReadLocale(reader);
                int numCollections = reader.ReadUInt16();
                Dictionary<ArchiveFileKey, int> usages = new(numCollections);
                for (int j = 0; j < numCollections; j++)
                {
                    ulong collectionNameHash = reader.ReadUInt64();
                    ulong collectionLocale = ReadLocale(reader);
                    int resourceIdx = reader.ReadUInt16();
                    usages.Add(new ArchiveFileKey(collectionNameHash, collectionLocale), resourceIdx);
                }
                _resourceUsages.Add(new ResourceKey(type, 0, id, locale), usages);

                if (locale != 0xFFFFFFFFFFFFFFFF)
                    _resourceLocales.GetOrAdd((type, id), () => []).Add(locale);
            }
        }

        private void ReadOriginalResourceFilePaths(BinaryReader reader)
        {
            int numPaths = reader.ReadInt32();
            for (int i = 0; i < numPaths; i++)
            {
                string filePath = reader.ReadString();
                ResourceType type = (ResourceType)reader.ReadByte();
                int id = reader.ReadInt32();
                _resourceKeysByOriginalFilePath[filePath] = new ResourceKey(type, id);
            }
        }

        private void ReadSoundUsages(BinaryReader reader)
        {
            int numSounds = reader.ReadInt32();
            for (int i = 0; i < numSounds; i++)
            {
                int id = reader.ReadInt32();
                int numUsages = reader.ReadInt32();
                HashSet<WwiseSoundBankItemReference> usages = new();
                for (int j = 0; j < numUsages; j++)
                {
                    int soundBankResourceId = reader.ReadInt32();
                    ulong soundBankLocale = ReadLocale(reader);
                    WwiseSoundBankItemReferenceType type = (WwiseSoundBankItemReferenceType)reader.ReadByte();
                    int index = reader.ReadInt32();
                    usages.Add(new WwiseSoundBankItemReference(soundBankResourceId, soundBankLocale, type, index));
                }
                _wwiseSoundUsages.Add(id, usages);
            }
        }

        private static ulong ReadLocale(BinaryReader reader)
        {
            return reader.ReadByte() == 0 ? 0xFFFFFFFFFFFFFFFF : reader.ReadUInt64();
        }

        public void Save(string archiveFolderPath)
        {
            using Stream stream = File.Create(Path.Combine(archiveFolderPath, FileName));
            BinaryWriter writer = new BinaryWriter(stream);

            writer.Write(Version);

            WriteResourceUsages(writer);
            WriteOriginalResourceFilePaths(writer);
            WriteSoundUsages(writer);
        }

        private void WriteResourceUsages(BinaryWriter writer)
        {
            writer.Write(_resourceUsages.Count);
            foreach ((ResourceKey resource, Dictionary<ArchiveFileKey, int> usages) in _resourceUsages)
            {
                writer.Write((byte)resource.Type);
                writer.Write(resource.Id);
                WriteLocale(writer, resource.Locale);
                writer.Write((ushort)usages.Count);
                foreach ((ArchiveFileKey collectionKey, int resourceIdx) in usages)
                {
                    writer.Write(collectionKey.NameHash);
                    WriteLocale(writer, collectionKey.Locale);
                    writer.Write((ushort)resourceIdx);
                }
            }
        }

        private void WriteOriginalResourceFilePaths(BinaryWriter writer)
        {
            writer.Write(_resourceKeysByOriginalFilePath.Count);
            foreach ((string filePath, ResourceKey resourceKey) in _resourceKeysByOriginalFilePath)
            {
                writer.Write(filePath);
                writer.Write((byte)resourceKey.Type);
                writer.Write(resourceKey.Id);
            }
        }

        private void WriteSoundUsages(BinaryWriter writer)
        {
            writer.Write(_wwiseSoundUsages.Count);
            foreach ((int soundId, HashSet<WwiseSoundBankItemReference> usages) in _wwiseSoundUsages)
            {
                writer.Write(soundId);
                writer.Write(usages.Count);
                foreach (WwiseSoundBankItemReference usage in usages)
                {
                    writer.Write(usage.BankResourceId);
                    WriteLocale(writer, usage.BankResourceLocale);
                    writer.Write((byte)usage.Type);
                    writer.Write(usage.Index);
                }
            }
        }

        private static void WriteLocale(BinaryWriter writer, ulong locale)
        {
            if (locale == 0xFFFFFFFFFFFFFFFF)
            {
                writer.Write((byte)0);
            }
            else
            {
                writer.Write((byte)1);
                writer.Write(locale);
            }
        }
    }
}
