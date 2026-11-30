{
  writeShellApplication,
  coreutils,
  curl,
  jq,
  openssl,
}:
writeShellApplication {
  name = "circus-github-token";
  runtimeInputs = [
    coreutils
    curl
    jq
    openssl
  ];
  text = builtins.readFile ../scripts/circus-github-token.sh;
}
