### Fixed

- On Linux and macOS the completion marker check now starts its walk only from the directory
  found at the working directory's path before the marker path was resolved; when the working
  directory, or a directory above it, is replaced after that, the marker counts as missing.
