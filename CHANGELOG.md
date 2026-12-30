# Changelog

All notable changes to DotaWatch are documented here.

DotaWatch follows Semantic Versioning. Release notes are generated from
Conventional Commits by semantic-release.

## [1.1.1](https://github.com/abduk%61birov/dotawatch/compare/v1.1.0...v1.1.1) (2026-12-25)

### Fixed

* harden provider normalization and match processing ([6dd2b42](https://github.com/abduk%61birov/dotawatch/commit/6dd2b423084a1d609a67bc0bc59288a5658f2bed))

## [1.1.0](https://github.com/abduk%61birov/dotawatch/compare/v1.0.2...v1.1.0) (2026-12-14)

### Added

* integrate redesigned match cards and harden delivery ([b165d51](https://github.com/abduk%61birov/dotawatch/commit/b165d51299c8d3c784736ac444b62ac038c9b2c5))

### Fixed

* restore match previews and preserve series scores across restarts ([2c11f42](https://github.com/abduk%61birov/dotawatch/commit/2c11f4273c97a2cd3d57b426d25f2d479d4ae883))

## [1.0.2](https://github.com/abduk%61birov/dotawatch/compare/v1.0.1...v1.0.2) (2026-12-08)

### Fixed

* finalize DotaWatch reliability and CI checks ([#2](https://github.com/abdukabirov/dotawatch/pull/2)) ([5e6be8c](https://github.com/abduk%61birov/dotawatch/commit/5e6be8c53a17c511f21a86564a3c4cab16a3a0f2))

## [1.0.1](https://github.com/abduk%61birov/dotawatch/compare/v1.0.0...v1.0.1) (2026-12-07)

### Fixed

* reliable series score and map number ([#1](https://github.com/abdukabirov/dotawatch/pull/1)) ([aa80786](https://github.com/abduk%61birov/dotawatch/commit/aa8078634dfc62a173ceb03aa456aa18c456ba00))

## 1.0.0 (2026-12-01)

### Added

* add Dota 2 match feed bot ([0e27460](https://github.com/abdukabirov/dotawatch/commit/0e2746059b30348efa4238a9dbac1721891d29d7))
* filter match discovery to tier-one tournaments ([3280d92](https://github.com/abdukabirov/dotawatch/commit/3280d92f2a5e3a2b7453a2cccd6bc3b7c729b527))
* improve tournament coverage and match branding ([f01f5e4](https://github.com/abdukabirov/dotawatch/commit/f01f5e424cc27b3022ebae994539cc78a02548fa))
* improve tournament discovery and preview readiness ([5dc3405](https://github.com/abdukabirov/dotawatch/commit/5dc34050d705dbd34e39841d32e000fa3c34d4b1))
* support EWC tournaments and improve result images ([8a2812d](https://github.com/abdukabirov/dotawatch/commit/8a2812dd256d6433eec6651887354c30a41f5915))

### Fixed

* build series context from match summaries ([e2c3f73](https://github.com/abdukabirov/dotawatch/commit/e2c3f73d53dda0b85c95941aa2a13a10c5bba9a6))
* cache OpenDota league metadata ([a0df274](https://github.com/abdukabirov/dotawatch/commit/a0df274b789a3f586fa8cdbcdee8b2a60942317d))
* display best-of series scores accurately ([490c881](https://github.com/abdukabirov/dotawatch/commit/490c881e4b54a9d36f795593de739f9cea1abc15))
* harden match discovery and delivery resilience ([ca1d9f0](https://github.com/abdukabirov/dotawatch/commit/ca1d9f002119a9e29e61354359b0e146cc2151c8))
* identify neutral enhancements from item metadata ([12fd591](https://github.com/abdukabirov/dotawatch/commit/12fd59187c31075915ff5b51949bdf19efa174b0))
* infer series from team IDs when metadata is missing ([541f084](https://github.com/abdukabirov/dotawatch/commit/541f084b94fb753367f51774e44a123bd695edcc))
* persist recovery preview delivery state ([0045f57](https://github.com/abdukabirov/dotawatch/commit/0045f57b90043707325c1624de9efc9c5d508a4e))
* prevent duplicate recovery previews ([eba6378](https://github.com/abdukabirov/dotawatch/commit/eba63787970461e6871875ca324a73f877adcb3e))
