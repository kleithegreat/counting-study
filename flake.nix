{
  description = "CS/INFO 5306 Project 3 — lottery vs. fixed bonus counting study";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/78cc855faf4382e44b781c23bf9f456b924ef0e2";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      prolific = pkgs: pkgs.buildGoModule rec {
        pname = "prolific";
        version = "1.3.4";
        src = pkgs.fetchFromGitHub {
          owner = "prolific-oss";
          repo = "cli";
          rev = "v${version}";
          hash = "sha256-+yppHR+qp9MM0jv7euKtyVnljak0k5Cqy8oDtwErHLM=";
        };
        vendorHash = "sha256-lOre4t2j6ww8XKNY8VqXKcSQNDZW7wFKwCt4ll/Slsc=";
        subPackages = [ "cmd/prolific" ];
        doCheck = false;
      };
    in {
      packages = forAll (pkgs: { prolific = prolific pkgs; });

      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          name = "counting-study";
          packages = [
            (pkgs.python3.withPackages (ps: with ps; [
              pandas
              numpy
              scipy
              statsmodels
              matplotlib
              tabulate
              pillow
              playwright
            ]))
            pkgs.chromium
            (prolific pkgs)
          ];
        };
      });
    };
}
