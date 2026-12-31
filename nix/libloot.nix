{
  lib,
  buildPythonPackage,
  fetchFromGitHub,
  rustPlatform,
}:

buildPythonPackage (finalAttrs: {
  pname = "libloot";
  version = "0.29.9";
  pyproject = true;

  src = fetchFromGitHub {
    owner = "loot";
    repo = "libloot";
    rev = "351331a61f648c8b145c36ab6ddd62152dbae432";
    hash = "sha256-Cq8Ec2DRX4Mv64iPQ65U13e3MDW+W6zrbuW0Lakx1yQ=";
  };

  cargoDeps = rustPlatform.fetchCargoVendor {
    inherit (finalAttrs) src;
    hash = "sha256-uVkS8fkFke4BdZuypV1iqlBpVbm4Ks9SIzkJbKK6CIM=";
  };

  nativeBuildInputs = [
    rustPlatform.cargoSetupHook
    rustPlatform.maturinBuildHook
  ];

  buildAndTestSubdir = "python";
  maturinBuildFlags = [ "--locked" ];
  env.LIBLOOT_REVISION = finalAttrs.src.rev;

  doCheck = false;
  pythonImportsCheck = [ "loot" ];

  meta = {
    description = "Python bindings for LOOT's plugin metadata and sorting library";
    homepage = "https://github.com/loot/libloot";
    license = lib.licenses.gpl3Plus;
    platforms = lib.platforms.linux;
  };
})
