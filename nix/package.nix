{ lib, python3Packages }:
python3Packages.buildPythonApplication {
  pname = "circus-extras";
  version = "0.1.0";
  pyproject = true;
  src = lib.cleanSource ../.;
  build-system = [ python3Packages.setuptools ];
  dependencies = [ python3Packages.boto3 ];
  nativeCheckInputs = [ python3Packages.pytestCheckHook ];
  pythonImportsCheck = [ "circus_extras" ];
  meta.mainProgram = "circus-extras";
}
