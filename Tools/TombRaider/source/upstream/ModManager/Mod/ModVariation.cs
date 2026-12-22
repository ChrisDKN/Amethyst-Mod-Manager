using System;
using System.Collections.Generic;
using System.IO;
using TrRebootTools.Shared.Cdc;

namespace TrRebootTools.ModManager.Mod
{
    internal abstract class ModVariation : IDisposable
    {
        public ModVariation(string name, string? description, string? image)
        {
            Name = name;
            Description = description;
            Image = image;
        }

        public string Name
        {
            get;
        }

        public string? Description
        {
            get;
        }

        public string? Image
        {
            get;
        }

        public abstract IEnumerable<ArchiveFileKey> Files
        {
            get;
        }

        public abstract Stream? OpenFile(ArchiveFileKey key);

        public abstract IEnumerable<ResourceKey> Resources
        {
            get;
        }

        public abstract Stream? OpenResource(ResourceKey resourceKey);

        public override string ToString()
        {
            return Name;
        }

        public virtual void Dispose()
        {
        }
    }
}
