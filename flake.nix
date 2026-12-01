{
  description = "External dashboard and autoscaler adapter for Circus CI";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAll = nixpkgs.lib.genAttrs systems;
    in
    {
      lib.githubTokenMinter = pkgs: pkgs.callPackage ./nix/github-token.nix { };
      nixosModules.default = import ./nix/module.nix;
      overlays.default = final: _prev: {
        circus-extras = final.callPackage ./nix/package.nix { };
      };
      packages = forAll (
        system:
        let
          circus-extras = nixpkgs.legacyPackages.${system}.callPackage ./nix/package.nix { };
        in
        {
          inherit circus-extras;
          default = circus-extras;
        }
      );
    };
}
