"""Function-local resource trace verifier. Only stable facts leave the graph."""

from dataclasses import dataclass
from enum import Enum

from inventory import identity_key


class State(str, Enum):
    UNWRITTEN = 'not-yet-written'
    LIVE = 'live'
    MOVED = 'moved'
    DROPPED = 'dropped'


@dataclass(frozen=True)
class Fact:
    operation: str
    place: tuple
    generation: int | None
    state: State
    sources: tuple[int, ...] = ()


def contains(parent, child):
    return child[:len(parent)] == parent


class SourceGraph:
    def __init__(self, owner, revision):
        self.context = (owner, revision)
        self.facts = []
        self.current = {}
        self.accesses = {}
        self.generation = 0

    def _emit(self, operation, place, generation, state, *sources):
        index = len(self.facts)
        self.facts.append(Fact(operation, place, generation, state, sources))
        return index

    def declare(self, record):
        key = identity_key('local', record)
        if not key or key[1:3] != self.context or key in self.current:
            raise ValueError('invalid or duplicate local')
        self.current[key] = self._emit('declare', key, None, State.UNWRITTEN)
        return key

    def _tree(self, place):
        if place not in self.current:
            raise ValueError('unknown place or inactive variant')
        return [path for path in self.current if contains(place, path)]

    def _live(self, place):
        tree = self._tree(place)
        if any(self.facts[self.current[path]].state != State.LIVE for path in tree):
            raise ValueError('not fully live')
        return tree

    def _exclusive(self, place, shared=False):
        for index, unique in self.accesses.items():
            if shared and not unique:
                continue
            other = self.facts[index].place
            if contains(other, place) or contains(place, other):
                raise ValueError('outstanding derived access')

    def _vacant(self, place):
        self._exclusive(place)
        for path in self._tree(place):
            if self.facts[self.current[path]].state == State.LIVE:
                raise ValueError('cleanup required before overwrite')
        if len(place) > 5 and self.facts[self.current[place[:-1]]].state != State.LIVE:
            raise ValueError('invalid parent')

    def stage(self, place):
        self._vacant(place)
        previous = self.current[place]

        def publish(fields=(), variant=None):
            if self.current[place] != previous:
                raise ValueError('stale staging operation')
            return self.write(place, fields, variant)

        return publish

    def write(self, place, fields=(), variant=None):
        self._vacant(place)
        paths = {place}
        prefix = place
        if variant is not None:
            prefix += (('variant', variant),)
            paths.add(prefix)
        for field in fields:
            for depth in range(1, len(field) + 1):
                paths.add(prefix + field[:depth])
        previous = self.current[place]
        for path in self._tree(place):
            del self.current[path]
        self.generation += 1
        for path in sorted(paths, key=lambda path: (len(path), repr(path))):
            source = previous if path == place else self.current[path[:-1]]
            operation = 'write' if path == place else 'project'
            self.current[path] = self._emit(operation, path, self.generation, State.LIVE, source)

    def read(self, place):
        tree = self._live(place)
        self._exclusive(place, shared=True)
        return self._emit('read', place, self.facts[self.current[place]].generation,
                          State.LIVE, *(self.current[path] for path in tree))

    def borrow(self, place, mutable=False):
        self._live(place)
        self._exclusive(place, shared=not mutable)
        source = self.current[place]
        index = self._emit('borrow-mut' if mutable else 'borrow', place,
                           self.facts[source].generation, State.LIVE, source)
        self.accesses[index] = mutable
        return index

    def derived(self, index, capture=False):
        if index not in self.accesses:
            raise ValueError('expired access')
        origin = self.facts[index]
        result = self._emit('capture' if capture else 'derived-read', origin.place,
                            origin.generation, State.LIVE, index)
        if capture:
            self.accesses[result] = self.accesses[index]
            if self.accesses[index]:
                del self.accesses[index]
        return result

    def end(self, index):
        if index not in self.accesses:
            raise ValueError('expired access')
        del self.accesses[index]
        origin = self.facts[index]
        self._emit('end', origin.place, origin.generation, State.DROPPED, index)

    def move(self, place, destination, capture=False):
        tree = self._live(place)
        self._exclusive(place)
        self._vacant(destination)
        previous = self.current[destination]
        for path in self._tree(destination):
            del self.current[path]
        for path in tree:
            source = self.current[path]
            generation = self.facts[source].generation
            moved = self._emit('move', path, generation, State.MOVED, source)
            self.current[path] = moved
            target = destination + path[len(place):]
            self.current[target] = self._emit('capture-move' if capture else 'transfer',
                                              target, generation, State.LIVE, moved, previous)

    def cleanup(self, place):
        self._exclusive(place)
        tree = sorted(self._tree(place), key=len, reverse=True)
        if self.facts[self.current[place]].state != State.LIVE:
            raise ValueError('no cleanup obligation')
        for path in tree:
            source = self.current[path]
            fact = self.facts[source]
            if fact.state == State.LIVE:
                self.current[path] = self._emit('cleanup', path, fact.generation,
                                                State.DROPPED, source)
