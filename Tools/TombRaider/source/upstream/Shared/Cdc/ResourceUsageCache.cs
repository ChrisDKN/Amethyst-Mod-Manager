using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.ExceptionServices;
using System.Threading;
using System.Threading.Tasks;
using TrRebootTools.Shared.Util;

namespace TrRebootTools.Shared.Cdc
{
    public class ResourceUsageCache
    {
        private const string FileName = "resourceusage.bin";
        private const int Version = 9;

        private readonly ResourceUsageCache? _baseCache;
        private ConcurrentDictionary<ResourceKey, string?>? _preparedNames;
        private ConcurrentDictionary<(int, ulong, ResourceDescriptor), (int[], int[])>? _preparedSoundBanks;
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

        /// <summary>Same result as the sequential overload, but reads the archives from several threads.</summary>
        public void AddArchiveSet(ArchiveSet archiveSet, Func<ArchiveSet> openArchiveSet, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            ConcurrentBag<ArchiveSet> pool = [];
            try
            {
                progress?.Begin("Creating resource usage cache...");
                AddFilesParallel(archiveSet, openArchiveSet, pool, progress, cancellationToken);
            }
            catch (AggregateException ex)
            {
                ExceptionDispatchInfo.Throw(ex.Flatten().InnerExceptions[0]);
            }
            finally
            {
                foreach (ArchiveSet workerSet in pool)
                {
                    workerSet.Dispose();
                }
                _preparedNames = null;
                _preparedSoundBanks = null;
                progress?.End();
            }
        }

        private void AddFilesParallel(ArchiveSet archiveSet, Func<ArchiveSet> openArchiveSet, ConcurrentBag<ArchiveSet> pool, ITaskProgress? progress, CancellationToken cancellationToken)
        {
            const int batchSize = 256;
            // Archive streams are not thread-safe, so every worker uses its own archive set.
            ParallelOptions options = new()
            {
                CancellationToken = cancellationToken,
                MaxDegreeOfParallelism = Math.Clamp(Environment.ProcessorCount - 1, 1, 4)
            };
            void Run(int count, Action<int, ArchiveSet> body) =>
                Parallel.For(0, count, options,
                             () => pool.TryTake(out ArchiveSet? pooled) ? pooled : openArchiveSet(),
                             (i, _, workerSet) => { body(i, workerSet); return workerSet; },
                             pool.Add);

            List<ArchiveFileDescriptor> collectionFiles = GetCollectionFiles(archiveSet.Files, archiveSet);
            ulong localePlatformMask = CdcGameInfo.Get(archiveSet.Game).LocalePlatformMask;
            bool parseWwiseSoundBanks = CdcGameInfo.Get(archiveSet.Game).UsesWwise;
            HashSet<(int, ulong, ResourceDescriptor)> seenSoundBanks = [];
            object progressLock = new();

            for (int start = 0; start < collectionFiles.Count; start += batchSize)
            {
                int count = Math.Min(batchSize, collectionFiles.Count - start);
                int batchStart = start;
                ResourceCollection?[] collections = new ResourceCollection?[count];
                Run(count, (i, workerSet) => collections[i] = workerSet.GetResourceCollection(collectionFiles[batchStart + i]));

                // Plan in the original order: a name comes from the first collection that uses the resource.
                HashSet<ResourceKey> planned = [];
                List<(ResourceCollection Collection, List<ResourceDescriptor> Resources)> nameJobs = [];
                List<ResourceDescriptor> soundBankJobs = [];
                foreach (ResourceCollection? collection in collections)
                {
                    if (collection == null)
                        continue;

                    List<ResourceDescriptor>? animations = null;
                    foreach (ResourceDescriptor resource in collection.Resources)
                    {
                        if ((resource.Locale & localePlatformMask) != localePlatformMask)
                            continue;

                        if (!_resourceUsages.ContainsKey(resource) && planned.Add(resource))
                        {
                            // Animation names come from the collection's library, which is loaded once per collection.
                            if (resource.Type != ResourceType.Animation)
                            {
                                nameJobs.Add((collection, [resource]));
                            }
                            else if (animations != null)
                            {
                                animations.Add(resource);
                            }
                            else
                            {
                                animations = [resource];
                                nameJobs.Add((collection, animations));
                            }
                        }
                        if (resource.Type == ResourceType.SoundBank && parseWwiseSoundBanks &&
                            seenSoundBanks.Add((resource.Id, resource.Locale, resource)))
                        {
                            soundBankJobs.Add(resource);
                        }
                    }
                }

                int completedJobs = 0;
                int totalJobs = nameJobs.Count + soundBankJobs.Count;
                void CompleteJob()
                {
                    int completed = Interlocked.Increment(ref completedJobs);
                    if (progress == null || completed % 64 != 0)
                        return;

                    lock (progressLock)
                    {
                        progress.Report((batchStart + count * ((float)completed / totalJobs)) / collectionFiles.Count);
                    }
                }

                ConcurrentDictionary<ResourceKey, string?> names = new();
                Run(nameJobs.Count, (i, workerSet) =>
                {
                    foreach (ResourceDescriptor resource in nameJobs[i].Resources)
                    {
                        names[resource] = ResourceNaming.ReadOriginalFilePath(workerSet, nameJobs[i].Collection, resource);
                    }
                    CompleteJob();
                });
                ConcurrentDictionary<(int, ulong, ResourceDescriptor), (int[], int[])> soundBanks = new();
                Run(soundBankJobs.Count, (i, workerSet) =>
                {
                    ResourceDescriptor resource = soundBankJobs[i];
                    soundBanks[(resource.Id, resource.Locale, resource)] = ReadWwiseSoundIds(workerSet, resource);
                    CompleteJob();
                });

                _preparedNames = names;
                _preparedSoundBanks = soundBanks;
                foreach (ResourceCollection? collection in collections)
                {
                    if (collection != null)
                        AddResourceCollection(archiveSet, collection);
                }
                progress?.Report((float)(start + count) / collectionFiles.Count);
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
            List<ArchiveFileDescriptor> collectionFiles = GetCollectionFiles(files, archiveSet);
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

        private static List<ArchiveFileDescriptor> GetCollectionFiles(IEnumerable<ArchiveFileDescriptor> files, ArchiveSet archiveSet)
        {
            return files.Where(f => CdcHash.Lookup(f.NameHash, archiveSet.Game)?.EndsWith(".drm") ?? false).ToList();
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
                string? originalFilePath = _preparedNames != null
                    ? _preparedNames[resource]
                    : _resourceNames != null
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
            int[] embeddedSoundIds;
            int[] referencedSoundIds;
            if (_preparedSoundBanks == null)
                (embeddedSoundIds, referencedSoundIds) = ReadWwiseSoundIds(archiveSet, resource);
            else if (!_preparedSoundBanks.TryRemove((resource.Id, resource.Locale, resource), out var prepared))
                return;     // Already added through an earlier collection
            else
                (embeddedSoundIds, referencedSoundIds) = prepared;

            int index = 0;
            foreach (int soundId in embeddedSoundIds)
            {
                _wwiseSoundUsages.GetOrAdd(soundId, () => [])
                                 .Add(new WwiseSoundBankItemReference(resource.Id, resource.Locale, WwiseSoundBankItemReferenceType.DataIndex, index++));
            }

            index = 0;
            foreach (int soundId in referencedSoundIds)
            {
                _wwiseSoundUsages.GetOrAdd(soundId, () => [])
                                 .Add(new WwiseSoundBankItemReference(resource.Id, resource.Locale, WwiseSoundBankItemReferenceType.Event, index++));
            }
        }

        private static (int[] Embedded, int[] Referenced) ReadWwiseSoundIds(ArchiveSet archiveSet, ResourceDescriptor resource)
        {
            using Stream stream = archiveSet.OpenResource(resource);
            WwiseSoundBank bank = new(stream);
            return (bank.EmbeddedSounds.Keys.ToArray(), bank.ReferencedSoundIds.ToArray());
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
