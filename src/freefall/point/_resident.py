"""Own llama-server until the brain's pipe closes, even on SIGKILL."""
import select
from pathlib import Path
import subprocess
import sys


def supervise(directory, argv):
    try:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL) as server:
            try:
                while server.poll() is None:
                    if select.select([sys.stdin], [], [], 0.5)[0]:
                        break
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(3)
                    except subprocess.TimeoutExpired:
                        server.kill()
    finally:
        folder = Path(directory)
        socket = folder / "model.sock"
        if socket.is_socket():
            socket.unlink()
        folder.rmdir()


if __name__ == "__main__":
    supervise(sys.argv[1], sys.argv[2:])
