---
bump: patch
---
Browse opens quickly on a big index on an array disk, and its searches and filters read far less of it.

### Fixed

- Browse no longer reads the whole index for its year, camera, artist and codec lists after every restart, every scan and every five minutes of one (over two minutes from a cold array disk, with the page's other reads waiting behind it). Jobs save the lists with the other totals; until the next one does, Browse says the lists fill in then, or with **Recount totals** in Setup.
- A list of photos no longer asks for its 100 thumbnails all at once: they are made two at a time, so opening another folder answers at once instead of waiting behind them, and thumbnails of a page you left are not made.
- A name search from the top of a share counts its matches from the index of names, reading about a fifth of what it read before.
- Year and camera filters find a page's files from the indexes before reading them (about a third of the disk reads), and **Duplicates only** skips files with no copies without reading them (over ten times fewer on a disk with few duplicates).
