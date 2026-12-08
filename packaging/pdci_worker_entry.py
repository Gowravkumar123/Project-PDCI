"""PyInstaller entry point for the standalone worker executable.

Run as __main__ by the frozen exe; imports the package absolutely so the
launcher's relative imports resolve correctly.
"""

from pdci.worker.launcher import main

if __name__ == "__main__":
    main()
