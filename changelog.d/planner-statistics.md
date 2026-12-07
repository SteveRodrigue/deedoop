---
bump: patch
---
SQLite now knows which tables are small, so pages that join marks or archives with your files no longer read every file first.

### Changed

- At every start deedoop writes fixed planner statistics for its small tables (marks, archives, jobs, sign-in), the same on every install. A count of the marks that read every file of a 2M-file index (3 s warm, minutes on a busy array disk) now reads only the marks (0.01 s). The big tables keep the plans they were tuned for.
- A new test loads every page and runs the main buttons on two synthetic indexes, one four times bigger than the other, and fails when a request's work grows with the index. The requests that still do are listed with the reason and are being fixed next.
