"""A real `chipchamp acp` process for tests: `serve()` on the main thread, on
the real stdin/stdout, with a scripted model. The first model call sleeps for
a minute — only a cancel gets the turn out of it — and prints to stdout on
the way in, which must never reach the protocol stream."""
import sys
import time

from chipchamp.acp import AcpServer
from chipchamp.agent.providers.base import ModelResponse


class SlowFirstCall:
    available = True
    model = "slow"
    ref = "fake:slow"
    max_tokens = 16384
    timeout = None
    audit = None

    def __init__(self):
        self.calls = 0

    def complete(self, system, transcript, tools, audit_items=None):
        self.calls += 1
        print("a stray print from inside a turn")
        if self.calls == 1:
            time.sleep(60)
        return ModelResponse(text="second turn answered", stop_reason="end_turn")


if __name__ == "__main__":
    gw = SlowFirstCall()
    AcpServer(sys.argv[1], gateway_factory=lambda c: gw).serve()
