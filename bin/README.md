# Windows launcher

**English** · [한국어](README.ko.md) · [Installation](../README.md)

Extracted releases use `bin/kai` on Linux and `kai.ps1` on Windows. Run setup again after relocation. The native launcher below is for Windows Git checkouts.

`setup.ps1` copies the native launcher from `.venv\Scripts\kai.exe` to `bin\kai.exe`. This lets Windows start `kai` directly without passing arguments such as `&`, `|`, or `^` through a batch file.

From the checkout, run `.\kai.ps1 integrate install path` to refresh the launcher and add this directory to your user PATH. Open a new terminal and run `kai --version`. To remove the PATH entry, run `.\kai.ps1 integrate uninstall path` from the checkout.
