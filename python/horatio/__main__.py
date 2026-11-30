"""`python -m horatio`, the same as running python/server.py. The package is not
installed into the environment, so this works only with python/ as the working
directory or on PYTHONPATH; python/server.py works from anywhere."""

from horatio import app

if __name__ == "__main__":
    app.cli(prog="python -m horatio")
