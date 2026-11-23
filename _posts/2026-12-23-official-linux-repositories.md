---
layout: post
title: "Announcing Official Linux Package Repositories"
description: "Vega Strike now provides official package repositories for Fedora, openSUSE, Rocky Linux, Debian, and Ubuntu with Stable and Testing channels."
author: BenjamenMeyer
date: 2026-12-23 00:00:00 +0000
categories: website announcements releases community
excerpt_separator: <!--more-->
---
The Vega Strike Development Team is excited to announce the launch of official Linux package repositories across major distributions, including Fedora, openSUSE, Rocky Linux / RHEL, Debian, and Ubuntu!
<!--more-->

We have endeavored to provide our community with the ability to use Vega Strike and its related games across multiple Linux distributions.
Until now, installing Vega Strike on Linux required manually downloading individual `.rpm` or `.deb` packages for both the engine and asset data from GitHub Releases.
With these official package repositories, installing, managing, and updating Vega Strike is now as seamless as running your native package manager (`dnf`, `zypper`, or `apt`).

## Supported Distributions

Official repository metadata and packages are now available for:

- **Fedora** (DNF / RPM) &mdash; Fedora 30 through 45
- **openSUSE Leap** (Zypper / YaST) &mdash; openSUSE Leap 15.2 through 16.0
- **Rocky Linux / RHEL / CentOS Stream** (DNF / RPM) &mdash; Enterprise Linux 8, 9, and 10 series
- **Debian** (APT) &mdash; Debian stretch, buster, bullseye, bookworm, and trixie
- **Ubuntu & Linux Mint** (APT) &mdash; Ubuntu 16.04 (xenial) through 26.04 (resolute) and Linux Mint releases

All packages are sourced directly from official GitHub Release binary assets with complete SHA-256 cryptographic verification (Fedora and Rocky stream directly from GitHub Releases via DNF, while Debian, Ubuntu, and openSUSE use lightweight verified downloader packages that fetch, checksum-verify, and cleanly track the official release payload).

## Stable and Testing Channels

To provide both stability for normal gameplay and early access to cutting-edge development builds, all repositories are divided into two distinct channels:

### 1. Stable Channel (Default)
The Stable channel delivers official, verified releases (such as 0.9.1, 0.9.0, and 0.8.0). It is enabled by default when you add the repository:
- **Fedora / Rocky Linux**: Standard repository enabled by default via the `vegastrike` repo configuration.
- **openSUSE**: Configured as the standard `vegastrike` repository.
- **Debian / Ubuntu**: Uses the `main` component in repository sources.

### 2. Testing Channel (Opt-in)
For players and testers who want to try the latest features, engine overhauls, and upcoming games, the Testing channel provides early access to preview builds, alphas, and betas (such as the 0.10.x and 0.11.x development milestones, *VSU: Black Paralysis*, and *Privateer: Wing Commander Universe*). It is disabled by default to keep your installation predictable, and can be easily enabled per-command or permanently.

## Game Packages & Friendly Aliases

Vega Strike packages are modular and can be installed side by side:
- **`vegastrike`**: The core Vega Strike 3D Space Flight Simulator engine.
- **`vsutcs`** *(alias: `vegastrike-upon-the-coldest-sea`)*: Game assets and campaign data for *Vega Strike: Upon the Coldest Sea*.
- **`vsubp`** *(alias: `vsu-black-paralysis`)*: Mini-game assets for *Vega Strike Universe: Black Paralysis* (Testing channel).
- **`pwcu`** *(alias: `vs-pwcu-privateer`)*: Game assets for *Privateer: Wing Commander Universe* (Testing channel).

Using package aliases (via `Provides` metadata), you can install either by the concise package name or the full title:
```bash
# Using short names
sudo dnf install vegastrike vsutcs

# Or using full names
sudo dnf install vegastrike vegastrike-upon-the-coldest-sea
```

## Quick Start Guide

### Fedora
```bash
sudo curl -sSL https://www.vega-strike.org/repositories/fedora/vegastrike-fedora.repo -o /etc/yum.repos.d/vegastrike-fedora.repo
sudo dnf install vegastrike vegastrike-upon-the-coldest-sea
```
To install testing builds (such as 0.10.x/0.11.x alphas, Black Paralysis, or PWCU):
```bash
sudo dnf install --enablerepo=vegastrike-testing vegastrike vegastrike-upon-the-coldest-sea
sudo dnf install --enablerepo=vegastrike-testing vegastrike vsu-black-paralysis
sudo dnf install --enablerepo=vegastrike-testing vegastrike pwcu
```

### openSUSE Leap
```bash
sudo zypper addrepo https://www.vega-strike.org/repositories/opensuse/vegastrike-opensuse.repo
sudo zypper refresh
sudo zypper install vegastrike vegastrike-upon-the-coldest-sea
```
To install from testing:
```bash
sudo zypper modifyrepo --enable vegastrike-testing
sudo zypper refresh
sudo zypper install --from vegastrike-testing vegastrike vegastrike-upon-the-coldest-sea
```

### Rocky Linux / RHEL / CentOS Stream
```bash
sudo dnf install epel-release
sudo curl -sSL https://www.vega-strike.org/repositories/rocky/vegastrike-rocky.repo -o /etc/yum.repos.d/vegastrike-rocky.repo
sudo dnf install vegastrike vegastrike-upon-the-coldest-sea
```
To install testing builds:
```bash
sudo dnf install --enablerepo=vegastrike-testing vegastrike vegastrike-upon-the-coldest-sea
```

### Debian & Ubuntu / Linux Mint
For Debian:
```bash
. /etc/os-release
sudo curl -sSL "https://www.vega-strike.org/repositories/debian/vegastrike-${VERSION_CODENAME}.sources" -o /etc/apt/sources.list.d/vegastrike.sources
sudo apt update
sudo apt install vegastrike vegastrike-upon-the-coldest-sea
```

For Ubuntu and Linux Mint:
```bash
. /etc/os-release
sudo curl -sSL "https://www.vega-strike.org/repositories/ubuntu/vegastrike-${VERSION_CODENAME}.sources" -o /etc/apt/sources.list.d/vegastrike.sources
sudo apt update
sudo apt install vegastrike vegastrike-upon-the-coldest-sea
```

To enable testing builds (including Black Paralysis and PWCU) on Debian or Ubuntu:
```bash
. /etc/os-release
echo "deb [trusted=yes] https://www.vega-strike.org/repositories/${ID} ${VERSION_CODENAME} testing" | sudo tee /etc/apt/sources.list.d/vegastrike-testing.list
sudo apt update
sudo apt install vegastrike vegastrike-upon-the-coldest-sea
```

## Explore the Repositories Portal

For interactive instructions, direct repository files, and complete channel configuration details, visit our new [Linux Package Repositories](/repositories/) portal.

If you encounter any issues with the repositories or packaging, please let us know on [Gitter.im][gitter] or the [Vega Strike Forums][forums]!

[gh]: https://github.com/vegastrike
[roadmap]: https://www.vega-strike.org/roadmap/
[gitter]: https://gitter.im/vegastrike/community
[forums]: https://forums.vega-strike.org/
