"""Drive a simulated Pico through the bounded host fixture transport."""

from pathlib import Path
from tempfile import TemporaryDirectory

from tests.support.pico_governance import Clock, EndpointStream


class NativeManagementStream:
    def __init__(self, executable, mode):
        self.directory = TemporaryDirectory()
        self.stream = EndpointStream(
            executable, Path(self.directory.name), Clock(), arguments=(mode,)
        )

    def command(self, **fields):
        return self.stream.command(fields)

    def read(self, maximum, deadline):
        return self.stream.read(maximum, deadline)

    def write(self, data, deadline):
        self.stream.write(data, deadline)

    def close(self):
        try:
            self.stream.close()
        finally:
            self.directory.cleanup()
