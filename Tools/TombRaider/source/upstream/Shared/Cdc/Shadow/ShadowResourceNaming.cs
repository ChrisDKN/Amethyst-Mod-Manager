using System.Collections.Generic;

namespace TrRebootTools.Shared.Cdc.Shadow
{
    internal class ShadowResourceNaming : ResourceNaming
    {
        private static readonly Dictionary<(ResourceType, ResourceSubType), string[]> _mappings =
            new()
            {
                { (ResourceType.Animation, 0),                      [".tr11anim"] },
                { (ResourceType.AnimationLib, 0),                   [".tr11animlib"] },
                { (ResourceType.CollisionModel, 0),                 [".tr11cmodel"] },
                { (ResourceType.Dtp, 0),                            [".tr11dtp"] },
                { (ResourceType.Dtp, ResourceSubType.StreamLayer),  [".tr11layer"] },
                { (ResourceType.GlobalContentReference, 0),         [".tr11contentref"] },
                { (ResourceType.Material, 0),                       [".tr11material"] },
                { (ResourceType.Model, ResourceSubType.CubeLut),    [".tr11cubelut"] },
                { (ResourceType.Model, ResourceSubType.Model),      [".tr11model"] },
                { (ResourceType.Model, ResourceSubType.ModelData),  [".tr11modeldata"] },
                { (ResourceType.Model, ResourceSubType.ShResource), [".tr11shresource"] },
                { (ResourceType.ObjectReference, 0),                [".tr11objectref"] },
                { (ResourceType.BlendShapeDriver, 0),               [".tr11drivers"] },
                { (ResourceType.Script, 0),                         [".tr11script"] },
                { (ResourceType.ShaderLib, 0),                      [".tr11shaderlib"] },
                { (ResourceType.SoundBank, 0),                      [".bnk"] },
                { (ResourceType.Texture, 0),                        [".dds"] }
            };

        protected override Dictionary<(ResourceType, ResourceSubType), string[]> Mappings => _mappings;

        protected internal override string? ReadOriginalFilePathInstance(ArchiveSet archiveSet, ResourceCollection collection, ResourceDescriptor resource)
        {
            if (resource.Type == ResourceType.Animation)
                return For(CdcGame.Rise).ReadOriginalFilePathInstance(archiveSet, collection, resource);

            return base.ReadOriginalFilePathInstance(archiveSet, collection, resource);
        }
    }
}
