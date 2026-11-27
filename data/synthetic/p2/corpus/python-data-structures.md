# CS210 Python Data Structures Reference

## Linked Lists and Deques

A singly linked list stores elements in discontiguous heap nodes connected by next pointers, supporting O(1) prepending at the head but O(n) positional indexing. In Python standard libraries, `collections.deque` implements a doubly linked block sequence enabling O(1) appends and pops from both ends.

## Hash Tables and Load Factors

Python dictionaries map hashable immutable keys to values using open-addressing probe tables that resize automatically once table load approaches two thirds capacity. Keys must define consistent `__hash__` and `__eq__` methods so equal objects always yield identical hash digests.

## Binary Heaps and Priority Queues

The `heapq` module maintains a min-heap invariant inside an ordinary Python list where parent index `i` stays smaller than or equal to children at indices `2i + 1` and `2i + 2`. Extracting the minimum item via `heappop` runs in O(log n) time while inspecting the smallest element via `heap[0]` takes O(1) time.

## Recursion Limits and Memoization

CPython caps call-stack depth at 1000 frames by default to guard against stack overflow on unbounded recursion. Pure overlapping-subproblem functions can cache previous outputs with `functools.lru_cache` or replace deep recursion with an explicit iterative queue or stack.
