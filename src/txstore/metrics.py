"""Storage metrics for tracking storage operations.

This module provides the StorageMetrics class for tracking read/write/delete
operations and their bytes transferred. Metrics can be exposed to Prometheus
or other monitoring systems via the dump() method.

Metrics tracked:
    - read_objects_total: Number of objects opened for reading by ``get_stream()``, and
      so by ``get()``, ``get_digests()``, and a ``transfer()`` source; a failed open bumps
      ``read_errors_total`` instead.
    - read_bytes: Bytes ``get()``, ``get_digests()``, and a ``transfer()`` source read
      (success path only); a caller reading ``get_stream()`` itself counts none.
    - read_errors_total: Number of failed opens, failed body reads, and size-cap refusals;
      the last two follow an open already counted in ``read_objects_total``.
    - write_objects_total: Number of objects successfully written.
    - write_bytes: Total bytes written (success path only).
    - write_errors_total: Number of write errors.
    - delete_objects_total: Number of objects deleted; a `move` that is not onto itself
      counts one, whether it renamed or copied then deleted.
"""

from dataclasses import dataclass, field, fields


# eq=False keeps identity equality and hashing, init=False the zero-argument constructor.
@dataclass(eq=False)
class StorageMetrics:
    """Metrics container for Storage operations.

    Tracks read, write, and delete operations along with bytes transferred
    and error counts. All counters start at zero and are incremented via
    the *_inc() methods.

    Attributes:
        read_objects_total (int): Number of successful object reads. Covers
            both whole-buffer ``get()`` and streaming ``get_stream()``; only
            the success path increments this counter, failures bump
            ``read_errors_total`` instead.
        read_bytes (int): Total bytes read (success path only).
        read_errors_total (int): Number of read errors.
        write_objects_total (int): Number of objects successfully written.
        write_bytes (int): Total bytes written (success path only).
        write_errors_total (int): Number of write errors.
        delete_objects_total (int): Number of objects deleted; a `move` that is not onto
            itself counts one.
    """

    read_objects_total: int = field(default=0, init=False)
    read_bytes: int = field(default=0, init=False)
    read_errors_total: int = field(default=0, init=False)
    write_objects_total: int = field(default=0, init=False)
    write_bytes: int = field(default=0, init=False)
    write_errors_total: int = field(default=0, init=False)
    delete_objects_total: int = field(default=0, init=False)

    def dump(self) -> dict[str, int]:
        """Return all metrics as a dictionary.

        Only the counters declared here, so a dataclass subclass's own fields stay out.

        Returns:
            Dict[str, int]: All metrics as key-value pairs.
        """
        return {f.name: getattr(self, f.name) for f in fields(StorageMetrics)}

    def read_objects_inc(self) -> None:
        """Increment ``read_objects_total`` by 1.

        Call this once ``get_stream()`` has opened the object; a failed open bumps
        ``read_errors_total`` instead. A body that fails or is refused later bumps
        ``read_errors_total`` too → [STORAGE.md](STORAGE.md#storage-abi).
        """
        self.read_objects_total += 1

    def read_bytes_inc(self, size: int) -> None:
        """Increment read_bytes by the given size.

        Args:
            size (int): Number of bytes to add.
        """
        self.read_bytes += size

    def read_errors_inc(self) -> None:
        """Increment read_errors_total by 1."""
        self.read_errors_total += 1

    def write_objects_inc(self) -> None:
        """Increment write_objects_total by 1."""
        self.write_objects_total += 1

    def write_bytes_inc(self, size: int) -> None:
        """Increment write_bytes by the given size.

        Args:
            size (int): Number of bytes to add.
        """
        self.write_bytes += size

    def write_errors_inc(self) -> None:
        """Increment write_errors_total by 1."""
        self.write_errors_total += 1

    def delete_objects_inc(self) -> None:
        """Increment delete_objects_total by 1."""
        self.delete_objects_total += 1
