using System;

namespace TrRebootTools.ModManager.Mod
{
    public class InstalledMod
    {
        private bool _enabled;

        public InstalledMod(int archiveId, string name, bool enabled)
        {
            ArchiveId = archiveId;
            Name = name;
            Enabled = enabled;
        }

        public int ArchiveId
        {
            get;
        }

        public string Name
        {
            get;
        }

        public bool Enabled
        {
            get { return _enabled; }
            set
            {
                if (value == _enabled)
                    return;

                _enabled = value;
                CheckedChanged?.Invoke(this, EventArgs.Empty);
            }
        }

        public event EventHandler? CheckedChanged;

        public override string ToString()
        {
            return Name;
        }
    }
}
