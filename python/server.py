# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "glances[web]>=4.5.9",
#     "docker>=7.1",
#     "python-dateutil",
#     "nvidia-ml-py",
#     "httpx",
# ]
# ///
"""
Start Horatio's server. The code is the `horatio` package beside this file;
horatio/app.py owns the application and the command line.

Run: uv run python python/server.py   (config.json must exist; ./install.sh creates it)
"""

from horatio import app

if __name__ == "__main__":
    app.cli()
