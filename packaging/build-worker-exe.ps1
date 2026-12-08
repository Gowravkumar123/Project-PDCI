# Build the standalone PDCI worker executable (Windows).
#
#   python -m pip install pyinstaller
#   ./packaging/build-worker-exe.ps1
#
# Output: dist/pdci-worker.exe  (a single self-contained file).
# Distribute that one file; on first run it asks for the controller URL + token
# and saves them to pdci-worker.ini next to it.
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

# Exclude heavy libraries the worker never imports (they can get pulled in from a
# data-science base environment and bloat the exe to hundreds of MB).
$excludes = @(
  "numpy","pandas","scipy","matplotlib","torch","tensorflow","cv2","pyarrow",
  "spacy","thinc","blis","sklearn","scikit-learn","sympy","numba","llvmlite",
  "transformers","IPython","notebook","jupyter","jupyterlab","tkinter"
)
$excludeArgs = $excludes | ForEach-Object { "--exclude-module"; $_ }

python -m PyInstaller --noconfirm --clean --onefile --console `
  --name pdci-worker `
  --paths . `
  --collect-submodules pdci `
  --collect-all pydantic `
  --collect-all pydantic_core `
  --collect-all pydantic_settings `
  @excludeArgs `
  packaging/pdci_worker_entry.py

Write-Host ""
Write-Host "Built: dist\pdci-worker.exe"
