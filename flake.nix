{
  description = "External dashboard and autoscaler adapter for Circus CI";
  outputs = _: {
    nixosModules.default = import ./nix/module.nix;
    overlays.default = final: _prev: {
      circus-extras = final.callPackage ./nix/package.nix { };
    };
  };
}
