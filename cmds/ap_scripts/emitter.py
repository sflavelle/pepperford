from collections import defaultdict

class EventEmitter:
    def __init__(self):
        self._events = defaultdict(list)

    def on(self, event_name, listener):
        """Register a listener for an event."""
        self._events[event_name].append(listener)

    def off(self, event_name, listener):
        """Detach a listener (used when an ItemLogSession stops)."""
        try:
            self._events[event_name].remove(listener)
        except ValueError:
            pass

    def emit(self, event_name, *args, **kwargs):
        """Emit an event and call all listeners."""
        for listener in list(self._events[event_name]):
            listener(*args, **kwargs)

# Create a global instance of the event emitter
event_emitter = EventEmitter()