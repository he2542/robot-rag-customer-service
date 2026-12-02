class MemoryHistory:
    def __init__(self, messages=()):
        self.messages = list(messages)

    def add_messages(self, messages):
        self.messages.extend(messages)
