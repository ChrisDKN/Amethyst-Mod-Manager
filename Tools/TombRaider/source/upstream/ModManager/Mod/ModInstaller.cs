using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using TrRebootTools.ModManager.Util;
using TrRebootTools.Shared;
using TrRebootTools.Shared.Cdc;
using TrRebootTools.Shared.Serialization;
using TrRebootTools.Shared.Util;

namespace TrRebootTools.ModManager.Mod
{
    public class ModInstaller
    {
        private record struct ResourceCollectionItem(ResourceCollection Collection, int ResourceIndex);

        private readonly ArchiveSet _archiveSet;
        private readonly ResourceUsageCache _gameResourceUsageCache;
        private readonly ResourceUsageCache.ResourceNameMemo? _resourceNames;
        private ResourceUsageCache? _unchangedResourceUsageCache;
        private bool _archiveReferencesUpdated;

        public ModInstaller(ArchiveSet archiveSet, ResourceUsageCache gameResourceUsageCache, bool appendOnlyBuild = false)
        {
            _archiveSet = archiveSet;
            _gameResourceUsageCache = gameResourceUsageCache;
            if (appendOnlyBuild)
                _resourceNames = new();
        }

        public InstalledMod? InstallFromFolder(string modName, string folderPath, ITaskProgress progress, CancellationToken cancellationToken)
        {
            ResourceUsageCache resourceUsageCache = _unchangedResourceUsageCache ?? GetFullResourceUsageCache();
            _unchangedResourceUsageCache = null;
            using ModPackage package = new FolderModPackage(modName, folderPath, true, _archiveSet, resourceUsageCache);
            if (package.Variations.Count > 0)
                throw new InvalidDataException("Select a mod variation before deployment");
            bool hasResources = package.Resources.Any();
            if (!hasResources && !package.Files.Any())
                return null;
            bool unchangedCollections = _resourceNames != null && _archiveReferencesUpdated && !hasResources &&
                package.Files.All(file => !(CdcHash.Lookup(file.NameHash, _archiveSet.Game)?.EndsWith(".drm") ?? false));
            InstalledMod installed = Install(package, null, false, progress, cancellationToken, resourceUsageCache);
            _archiveReferencesUpdated = true;
            if (unchangedCollections)
                _unchangedResourceUsageCache = resourceUsageCache;
            return installed;
        }

        public void ReinstallAll(ITaskProgress progress, CancellationToken cancellationToken)
        {
            List<OriginalModInfo> originalMods = [];
            foreach (IGrouping<int, Archive> archivesOfId in _archiveSet.Archives
                                                                        .Concat(_archiveSet.DuplicateArchives)
                                                                        .Where(a => a.ModName != null)
                                                                        .GroupBy(a => a.Id)
                                                                        .OrderByDescending(g => g.First().MetaData!.Version))
            {
                _archiveSet.CloseStreams();

                ArchiveMetaData metaData = archivesOfId.First().MetaData!;
                OriginalModInfo originalModInfo = new(
                    ModName: archivesOfId.First().ModName!,
                    Enabled: metaData.Enabled,
                    NfoFilePath: metaData.FilePath + ".orig",
                    ArchiveFilePaths: []
                );

                _archiveSet.Disable(archivesOfId.Key, _gameResourceUsageCache, progress, cancellationToken);

                File.Delete(originalModInfo.NfoFilePath);
                File.Move(metaData.FilePath, originalModInfo.NfoFilePath);

                foreach (string archiveFilePath in archivesOfId.Select(a => a.BaseFilePath))
                {
                    string origFilePath = archiveFilePath + ".orig";
                    File.Delete(origFilePath);
                    File.Move(archiveFilePath, origFilePath);
                    originalModInfo.ArchiveFilePaths.Add(origFilePath);
                }

                _archiveSet.Delete(archivesOfId.Key, _gameResourceUsageCache, progress, cancellationToken);
                originalMods.Insert(0, originalModInfo);
            }

            foreach (OriginalModInfo originalMod in originalMods)
            {
                using (ModPackage modPackage = new TigerModPackage(originalMod.NfoFilePath, originalMod.ArchiveFilePaths, _archiveSet.Game))
                {
                    InstalledMod installedMod = Install(modPackage, null, false, progress, cancellationToken);
                    if (installedMod == null)
                        continue;

                    if (!originalMod.Enabled)
                        _archiveSet.Disable([installedMod.ArchiveId], _gameResourceUsageCache, progress, cancellationToken);
                }

                File.Delete(originalMod.NfoFilePath);
                foreach (string archiveFilePath in originalMod.ArchiveFilePaths)
                {
                    File.Delete(archiveFilePath);
                }
            }
        }

        public void UpdateFlatModArchive(ITaskProgress progress, CancellationToken cancellationToken)
        {
            ArchiveIdentity? flattenedArchiveIdent = _archiveSet.GetActiveFlattenedModArchiveIdentity();
            if (flattenedArchiveIdent == null)
                return;

            List<TigerModPackage> modPackages = [];

            Archive? origGameArchive = _archiveSet.GetArchive(flattenedArchiveIdent.Id, 0);
            if (origGameArchive == null)
                throw new Exception($"Archive with ID {flattenedArchiveIdent.Id} not found");

            modPackages.Add(new TigerModPackage([origGameArchive], _archiveSet.Game));

            foreach (IGrouping<int, Archive> archivesOfId in _archiveSet.Archives
                                                                        .Where(a => a.ModName != null && a.MetaData!.Enabled)
                                                                        .GroupBy(a => a.Id)
                                                                        .OrderBy(g => g.First().MetaData!.Version))
            {
                modPackages.Add(new TigerModPackage(archivesOfId, _archiveSet.Game));
            }

            using var modPackage = new MultiTigerModPackage(flattenedArchiveIdent.FileName.Replace(".000.tiger", ""), modPackages);
            Install(modPackage, null, true, progress, cancellationToken);
        }

        private record OriginalModInfo(
            string ModName,
            bool Enabled,
            string NfoFilePath,
            List<string> ArchiveFilePaths
        );

        private InstalledMod Install(ModPackage modPackage, ModVariation? modVariation, bool flattened, ITaskProgress? progress, CancellationToken cancellationToken, ResourceUsageCache? preparedResourceUsageCache = null)
        {
            ArchiveSet? archiveSet = null;
            Dictionary<ulong, Archive>? archives = null;
            string modName = modPackage.Name;
            if (modVariation != null)
                modName += $" ({modVariation.Name})";

            try
            {
                progress?.Begin($"Installing mod {modName}...");

                _archiveSet.CloseStreams();
                ResourceUsageCache resourceUsageCache = flattened ? _gameResourceUsageCache : preparedResourceUsageCache ?? GetFullResourceUsageCache();
                archiveSet = !flattened ? _archiveSet : ArchiveSet.Open(_archiveSet.FolderPath, true, false, _archiveSet.Game);

                progress?.Begin($"Resolving resource collections for {modName}...");
                ResourceKeyLookup modResourceKeys = new(modPackage.Resources);
                if (modVariation != null)
                    AddModVariationResources(modResourceKeys, modVariation.Resources);

                Dictionary<ResourceKey, List<ResourceCollectionItemReference>> modResourceUsages =
                    modResourceKeys.ToDictionary(
                        r => r,
                        r => (r.Locale == 0xFFFFFFFFFFFFFFFF ? resourceUsageCache.GetResourceUsages(archiveSet, r.Type, r.Id)
                                                             : resourceUsageCache.GetResourceUsages(archiveSet, r)
                             ).ToList()
                );
                modResourceUsages.RemoveAll(p => p.Value.Count == 0);

                Dictionary<ArchiveFileKey, ResourceCollection> modResourceCollections = modResourceUsages.Values
                                                                                                         .SelectMany(c => c)
                                                                                                         .Select(c => c.CollectionReference)
                                                                                                         .Distinct()
                                                                                                         .ToDictionary(r => (ArchiveFileKey)r, r => archiveSet.GetResourceCollection(r)!);

                Dictionary<ResourceKey, List<ResourceCollectionItem>> modResourceCollectionItems =
                    modResourceUsages.ToDictionary(
                        p => p.Key,
                        p => p.Value
                              .Select(r => new ResourceCollectionItem(modResourceCollections[r.CollectionReference], r.ResourceIndex))
                              .ToList()
                    );

                Dictionary<ArchiveFileKey, HashSet<ResourceKey>> resourcesToAdd = GetResourcesToAdd(modPackage, modVariation, modResourceKeys, resourceUsageCache);
                AddResourcesToCollections(modResourceCollections, modResourceCollectionItems, resourcesToAdd, resourceUsageCache);

                if (!flattened && !modPackage.Files.Any() && modResourceCollectionItems.Count == 0)
                    throw new InvalidDataException($"Mod {modName} contains no applicable game files or resources");

                IEnumerable<ArchiveFileKey> fileKeys = modResourceCollections.Keys.Concat(modPackage.Files).Concat(modVariation?.Files ?? []);
                Dictionary<ulong, int> fileCountsByLocale = fileKeys.GroupBy(f => f.Locale).ToDictionary(g => g.Key, g => g.Count());
                fileCountsByLocale.TryAdd(0xFFFFFFFFFFFFFFFF, 0);

                archives = !flattened ? archiveSet.CreateModArchives(modName, fileCountsByLocale)
                                      : new() { { 0xFFFFFFFFFFFFFFFF, archiveSet.CreateFlattenedModArchive(fileCountsByLocale.Values.Sum()) } };

                progress?.Begin($"Writing resources for {modName}...");
                AddResourcesToArchive(archives[0xFFFFFFFFFFFFFFFF], modPackage, modVariation, modResourceCollectionItems, progress, cancellationToken);
                progress?.Begin($"Writing files for {modName}...");
                AddFilesToArchives(archives, modPackage, modVariation, modResourceCollections.Values);

                progress?.Begin($"Updating archive references for {modName}...");
                foreach (Archive archive in archives.Values.Distinct())
                {
                    archive.CloseStreams();
                    if (!flattened)
                        archiveSet.Add(archive, _gameResourceUsageCache, progress, cancellationToken, _resourceNames);
                }
                return new InstalledMod(archives.Values.First().Id, modName, true);
            }
            catch
            {
                if (archives != null)
                {
                    foreach (Archive archive in archives.Values.Distinct())
                    {
                        archive.CloseStreams();
                        if (archive.MetaData != null)
                            File.Delete(archive.MetaData.FilePath);

                        File.Delete(archive.BaseFilePath);
                    }
                }
                throw;
            }
            finally
            {
                archiveSet?.CloseStreams();
                progress?.End();
            }
        }

        public ResourceUsageCache GetFullResourceUsageCache()
        {
            ResourceUsageCache fullResourceUsageCache = new ResourceUsageCache(_gameResourceUsageCache, _resourceNames);
            using (ArchiveSet modArchiveSet = ArchiveSet.Open(_archiveSet.FolderPath, false, true, _archiveSet.Game))
            {
                fullResourceUsageCache.AddArchiveSet(modArchiveSet, null, CancellationToken.None);
            }
            return fullResourceUsageCache;
        }

        private void AddModVariationResources(ResourceKeyLookup modResourceKeys, IEnumerable<ResourceKey> variationResourceKeys)
        {
            foreach (ResourceKey resourceKey in variationResourceKeys)
            {
                if (modResourceKeys.Contains(resourceKey))
                {
                    string extension = ResourceNaming.GetExtension(resourceKey.Type, resourceKey.SubType, _archiveSet.Game);
                    throw new Exception($"The resource {resourceKey.Id}{extension} exists in both the base mod and the selected variation.");
                }
                modResourceKeys.Add(resourceKey);
            }
        }

        private Dictionary<ArchiveFileKey, HashSet<ResourceKey>> GetResourcesToAdd(
            ModPackage modPackage,
            ModVariation? modVariation,
            ResourceKeyLookup modResourceKeys,
            ResourceUsageCache fullResourceUsageCache)
        {
            Dictionary<ArchiveFileKey, HashSet<ResourceKey>> resourcesToAdd = new();
            foreach (ResourceKey modResourceKey in modResourceKeys)
            {
                HashSet<ResourceKey> externalResourceKeys = new();
                CollectExternalResourceKeys(modPackage, modVariation, modResourceKeys, modResourceKey, externalResourceKeys, fullResourceUsageCache);
                if (externalResourceKeys.Count == 0)
                    continue;

                foreach (ResourceCollectionItemReference modResourceUsage in fullResourceUsageCache.GetResourceUsages(_archiveSet, modResourceKey))
                {
                    resourcesToAdd.GetOrAdd(modResourceUsage.CollectionReference, () => []).UnionWith(externalResourceKeys);
                }
            }
            return resourcesToAdd;
        }

        private void CollectExternalResourceKeys(
            ModPackage modPackage,
            ModVariation? modVariation,
            ResourceKeyLookup modResourceKeys,
            ResourceKey resourceKey,
            HashSet<ResourceKey> allExternalResourceKeys,
            ResourceUsageCache fullResourceUsageCache)
        {
            if (!MightHaveRefDefinitions(resourceKey))
                return;

            ResourceDescriptor? resource = fullResourceUsageCache.GetResourceDescriptor(_archiveSet, resourceKey);
            if (resource != null && resource.RefDefinitionsSize == 0)
                return;

            List<ResourceKey> externalResourceKeys;
            Stream? resourceStream = null;
            try
            {
                if (modResourceKeys.Contains(resourceKey))
                    resourceStream = modVariation?.OpenResource(resourceKey) ?? modPackage.OpenResource(resourceKey)!;
                else if (resource != null)
                    resourceStream = _archiveSet.OpenResource(resource);
                else
                    return;

                if (!resourceStream.CanSeek)
                {
                    MemoryStream memResourceStream = new MemoryStream();
                    resourceStream.CopyTo(memResourceStream);
                    resourceStream.Close();
                    memResourceStream.Position = 0;
                    resourceStream = memResourceStream;
                }

                externalResourceKeys = ResourceReader.Create(resource, resourceStream, _archiveSet.Game)
                                                     .ExternalRefs
                                                     .SelectMany(r => GetLocaleSpecificResourceKeys(r.ExternalResource!.Value, modResourceKeys, fullResourceUsageCache))
                                                     .Select(r => GetResourceKeyWithAddedSubType(r, modResourceKeys))
                                                     .ToList();
            }
            finally
            {
                resourceStream?.Close();
            }

            foreach (ResourceKey externalResourceKey in externalResourceKeys)
            {
                if (resourceKey.SubType == ResourceSubType.Model && externalResourceKey.Type == ResourceType.Model)
                    continue;

                if (allExternalResourceKeys.Add(externalResourceKey))
                    CollectExternalResourceKeys(modPackage, modVariation, modResourceKeys, externalResourceKey, allExternalResourceKeys, fullResourceUsageCache);
            }
        }

        private static IEnumerable<ResourceKey> GetLocaleSpecificResourceKeys(ResourceKey resourceKey, ResourceKeyLookup modResourceKeys, ResourceUsageCache resourceUsageCache)
        {
            if (resourceKey.Locale != 0xFFFFFFFFFFFFFFFF)
            {
                yield return resourceKey;
                yield break;
            }

            IReadOnlyCollection<ulong> cacheLocales = resourceUsageCache.GetResourceLocales(resourceKey.Type, resourceKey.Id) ?? [];
            IReadOnlyCollection<ulong> modLocales = modResourceKeys.GetLocales(resourceKey.Type, resourceKey.Id) ?? [];
            if (cacheLocales.Count == 0 && modLocales.Count == 0)
            {
                yield return resourceKey;
                yield break;
            }

            foreach (ulong locale in cacheLocales.Union(modLocales))
            {
                yield return new ResourceKey(resourceKey.Type, resourceKey.SubType, resourceKey.Id, locale);
            }
        }

        private static ResourceKey GetResourceKeyWithAddedSubType(ResourceKey resourceKey, ResourceKeyLookup modResourceKeys)
        {
            switch (resourceKey.Type)
            {
                case ResourceType.Texture:
                    return new ResourceKey(ResourceType.Texture, ResourceSubType.Texture, resourceKey.Id, resourceKey.Locale);

                case ResourceType.Model:
                {
                    ResourceSubType? subType = modResourceKeys.GetSubType(resourceKey.Type, resourceKey.Id);
                    if (subType != null)
                        return new ResourceKey(resourceKey.Type, subType.Value, resourceKey.Id, resourceKey.Locale);

                    break;
                }
            }
            return resourceKey;
        }

        private void AddResourcesToCollections(
            Dictionary<ArchiveFileKey, ResourceCollection> modResourceCollections,
            Dictionary<ResourceKey, List<ResourceCollectionItem>> modResourceCollectionItems,
            Dictionary<ArchiveFileKey, HashSet<ResourceKey>> resourcesToAdd,
            ResourceUsageCache resourceUsageCache)
        {
            foreach ((ArchiveFileKey collectionKey, ICollection<ResourceKey> resourcesForCollection) in resourcesToAdd)
            {
                ResourceCollection? modCollection = modResourceCollections.GetValueOrDefault(collectionKey);
                if (modCollection == null)
                    continue;

                foreach (ResourceKey resourceKey in resourcesForCollection)
                {
                    if (modCollection.Contains(resourceKey))
                        continue;

                    int modCollectionResourceIdx = -1;
                    ResourceCollectionItemReference? existingUsage = resourceUsageCache.GetResourceUsages(_archiveSet, resourceKey).FirstOrDefault();
                    if (existingUsage != null)
                    {
                        ResourceCollection? sourceCollection = _archiveSet.GetResourceCollection(existingUsage.CollectionReference);
                        if (sourceCollection != null)
                            modCollectionResourceIdx = modCollection.Add(sourceCollection, existingUsage.ResourceIndex);
                    }
                    modResourceCollectionItems.GetOrAdd(resourceKey, () => []).Add(new ResourceCollectionItem(modCollection, modCollectionResourceIdx));
                }
            }
        }

        private void AddResourcesToArchive(
            Archive archive,
            ModPackage modPackage,
            ModVariation? modVariation,
            Dictionary<ResourceKey, List<ResourceCollectionItem>> modResourceCollectionItems,
            ITaskProgress? progress,
            CancellationToken cancellationToken)
        {
            int resourceIdx = 0;
            uint decompressionOffset = 0;
            foreach ((ResourceKey modResourceKey, List<ResourceCollectionItem> collectionItems) in modResourceCollectionItems)
            {
                cancellationToken.ThrowIfCancellationRequested();

                resourceIdx++;
                progress?.Report((float)resourceIdx / modResourceCollectionItems.Count);

                Stream? modResourceStream = modVariation?.OpenResource(modResourceKey) ?? modPackage.OpenResource(modResourceKey);
                if (modResourceStream == null)
                    continue;

                try
                {
                    uint? refDefinitionsSize = null;
                    if (MightHaveRefDefinitions(modResourceKey))
                    {
                        ResourceDescriptor? existingResource = collectionItems[0].ResourceIndex >= 0 ? collectionItems[0].Collection.Resources[collectionItems[0].ResourceIndex] : null;
                        if (existingResource == null || existingResource.RefDefinitionsSize > 0)
                            refDefinitionsSize = (uint)GetResourceRefDefinitionsSize(modPackage, modVariation, modResourceKey);
                    }

                    ArchiveBlobDescriptor newResourceBlob = archive.AddResource(modResourceStream);
                    ResourceDescriptor newResourceDesc =
                        new ResourceDescriptor(
                            modResourceKey.Type,
                            modResourceKey.SubType,
                            modResourceKey.Id,
                            modResourceKey.Locale,
                            newResourceBlob.ArchiveId,
                            newResourceBlob.ArchiveSubId,
                            newResourceBlob.ArchivePart,
                            newResourceBlob.Offset,
                            newResourceBlob.Length,
                            decompressionOffset,
                            refDefinitionsSize,
                            (uint)modResourceStream.Length - (refDefinitionsSize ?? 0)
                        );
                    foreach (ResourceCollectionItem collectionItem in collectionItems)
                    {
                        if (collectionItem.ResourceIndex < 0)
                            collectionItem.Collection.Add(newResourceDesc);
                        else
                            collectionItem.Collection.Set(collectionItem.ResourceIndex, newResourceDesc);
                    }

                    decompressionOffset += (uint)modResourceStream.Length;
                    decompressionOffset = (decompressionOffset + 0xF) & ~0xFu;
                }
                finally
                {
                    modResourceStream.Close();
                }
            }
        }

        private int GetResourceRefDefinitionsSize(ModPackage modPackage, ModVariation? modVariation, ResourceKey resourceKey)
        {
            using Stream stream = modVariation?.OpenResource(resourceKey) ?? modPackage.OpenResource(resourceKey)!;
            ResourceReader reader = ResourceReader.Create(stream, _archiveSet.Game);
            return reader.RefDefinitionsSize;
        }

        private static void AddFilesToArchives(Dictionary<ulong, Archive> archives, ModPackage modPackage, ModVariation? modVariation, IEnumerable<ResourceCollection> resourceCollections)
        {
            SortedDictionary<ArchiveFileKey, object> files = new();

            foreach (ArchiveFileKey fileKey in modPackage.Files)
            {
                files.Add(fileKey, modPackage);
            }

            if (modVariation != null)
            {
                foreach (ArchiveFileKey fileKey in modVariation.Files)
                {
                    files.Add(fileKey, modVariation);
                }
            }

            foreach (ResourceCollection resourceCollection in resourceCollections)
            {
                files.Add(new ArchiveFileKey(resourceCollection.NameHash, resourceCollection.Locale), resourceCollection);
            }

            foreach ((ArchiveFileKey fileKey, object value) in files)
            {
                switch (value)
                {
                    case ModPackage _:
                        AddFileToArchive(archives, fileKey, modPackage.OpenFile(fileKey));
                        break;

                    case ModVariation _:
                        AddFileToArchive(archives, fileKey, modVariation!.OpenFile(fileKey));
                        break;

                    case ResourceCollection resourceCollection:
                        MemoryStream collectionStream = new();
                        resourceCollection.Write(collectionStream);
                        collectionStream.TryGetBuffer(out ArraySegment<byte> collectionData);
                        archives[resourceCollection.Locale].AddFile(resourceCollection.NameHash, resourceCollection.Locale, collectionData);
                        break;
                }
            }
        }

        private static void AddFileToArchive(Dictionary<ulong, Archive> archives, ArchiveFileKey fileKey, Stream? stream)
        {
            if (stream == null)
                return;

            byte[] data = new byte[stream.Length];
            stream.Read(data, 0, data.Length);
            stream.Close();

            (archives.GetValueOrDefault(fileKey.Locale) ?? archives[0xFFFFFFFFFFFFFFFF]).AddFile(fileKey, data);
        }

        private static bool MightHaveRefDefinitions(ResourceKey resourceKey)
        {
            if (resourceKey.Type == ResourceType.Texture ||
                resourceKey.Type == ResourceType.ShaderLib ||
                resourceKey.Type == ResourceType.SoundBank)
                return false;

            return true;
        }
    }
}
