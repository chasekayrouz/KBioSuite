# KBioSuite

[![Kstack compares six gene clusters. Kblast shows gene neighborhoods and Local BLAST hits. Kannotate maps protein domains. Kmatch displays a predicted structure and its PDB matches.](docs/showcase.png)](https://github.com/chasekayrouz/KBioSuite)

Bioinformatics tools for Macs with Apple silicon. KBioSuite searches local sequences,
finds the genomic neighborhoods of a protein's relatives, annotates protein domains,
compares gene clusters and predicts a protein's structure to search for structural relatives.

| App | What it does |
| --- | --- |
| **Kblast** | Retrieves genomic neighborhoods of NCBI nr protein hits, or searches your own FASTA and GenBank sequences offline with BLAST+ |
| **Kannotate** | Annotates proteins and GenBank genes with Pfam and CDD domains, entirely on your Mac |
| **Kstack** | Compares and draws gene clusters from GenBank files; saves portable HTML projects and SVG figures |
| **Kmatch** | Predicts one protein's structure on your Mac and searches it against the PDB for structural homologs |
| **KBioSuite** | Launcher for the four apps above |

Each app runs on its own and works with ordinary files. Nothing is passed between
the apps automatically.

> **Status:** research software under active development. Domain annotations,
> predicted structures and homolog matches are hypotheses to check, not experimental
> evidence. See [Limitations](docs/user-guide.md#limitations).

## Requirements

- A Mac with Apple silicon (M1 or newer). Intel Macs are not supported.
- macOS 26 or later.
- About 300 MB for the apps. Kannotate and Kmatch also need large reference data,
  downloaded when you set them up (see [First-time setup](#first-time-setup)).
- An internet connection for Kblast's NCBI searches and for setup downloads.

## Installation

**1. Download.** Open the [latest release](https://github.com/chasekayrouz/KBioSuite/releases/latest)
and click the file whose name ends in `-macOS-arm64.pkg` to download it.

**2. Install.** Quit any open KBioSuite apps. Double-click the downloaded package,
click **Continue**, then **Install**, and enter an administrator password when asked.
The installer puts all five apps in **Applications › KBioSuite**. You can delete
the downloaded package after installation.

If you don't have an administrator account, ask whoever manages your Mac to install
the package. If Apple's Command Line Tools (or Xcode) are already on your Mac, you can
instead [build from source](#build-from-source) into your home Applications folder.

**3. Open an app.** In Finder, open **Applications › KBioSuite** and double-click
**KBioSuite** to open the launcher. The launcher finds the other four apps in that
folder. You can also open any of the five apps directly from Finder or Spotlight.

## First-time setup

Kblast's NCBI workspace and Kstack are ready to use. Kblast's Local workspace needs
BLAST+. Kannotate and Kmatch need tools and reference data that you install once.
Opening an app never installs tools or databases.

| App | Before first use | Download | Disk space |
| --- | --- | --- | --- |
| Kblast | NCBI searches need no setup. Local searches need BLAST+ | None from Kblast | Saved NCBI runs, Local Library and temporary search files |
| Kstack | Nothing | None | None |
| Kannotate | Install HMMER and BLAST+, then set up the databases | About 2.2 GB | About 9 GB (12 GiB free during setup) |
| Kmatch | Install Apple's Command Line Tools, then set up Boltz-2, Foldseek and PDB100 | About 9 GB | About 18 GB (allow 25 GB during setup) |

### Kannotate

Kannotate runs two standard search programs that you install yourself: **HMMER**
(`hmmscan`, `hmmpress`) and **NCBI BLAST+** (`rpsblast`, `blastdbcmd`).

1. Install [Homebrew](https://brew.sh) if you don't have it.
2. In **Terminal**, run:

   ```sh
   brew install hmmer blast
   ```

3. Open **Kannotate**. Under **Local databases**, open **Database setup & location**
   and click **Set up / verify databases**.

Setup downloads Pfam-A 38.2 from EBI and NCBI's current CDD release, checks Pfam
against its pinned checksum and CDD against NCBI's release notes, prepares them and
runs a public test protein through both. When it finishes, the status line reads
*ready* and names both releases. An installed CDD keeps its release when NCBI
publishes a newer one. If tools are missing, the status line names them.

Kannotate looks for the tools on its `PATH` and in `/opt/homebrew/bin`,
`/usr/local/bin` and `/usr/bin`. Apps opened from Finder don't see a conda
environment, so Homebrew is the simplest route. If you build from source and prefer
[Bioconda](https://bioconda.github.io) (`conda install -c conda-forge -c bioconda hmmer blast`),
run `uv run kannotate setup` once in a Terminal where that environment is active:
setup records where it found the tools.

### Kmatch

1. Install Apple's Command Line Tools (skip this if you have Xcode). In **Terminal**, run:

   ```sh
   xcode-select --install
   ```

   and confirm in the window that appears. Boltz-2 setup checks for these tools first
   and downloads nothing without them.
2. Open **Kmatch**. The **Dependencies & setup** panel opens by itself while anything
   is missing.
3. Click **Install** for **Boltz-2**, **Foldseek** and **PDB100**, one at a time:
   - **Boltz-2** (the structure predictor): downloads a pinned copy of the
     [uv](https://docs.astral.sh/uv/) installer tool (about 20 MB), Python 3.12 and
     the Boltz-2 packages (about 1 GB), and the model files (about 6 GB). About 10 GB
     on disk.
   - **Foldseek** (the structure search program): about 20 MB.
   - **PDB100** (the PDB structure database): about 2.3 GB to download and 8.5 GB on
     disk. Needs 12 GB free while it is set up.

An interrupted download resumes when you click the button again.

The panel also shows an **AlphaFold 3** card. It is optional and untested in Kmatch:
**Install AF3 code** installs AlphaFold 3's code only, without its model parameters,
and Kmatch doesn't offer AlphaFold 3 as a predictor. See
[AlphaFold 3 notes](docs/kmatch/af3.md).

### Kblast

Kblast opens in **NCBI Neighborhood Search**. Enter an email address in **NCBI
contact email** so NCBI can contact you about your searches. An optional NCBI API
key speeds up genomic record retrieval. [NCBI contact settings](docs/user-guide.md#ncbi-contact-email-and-api-key)

For **Local BLAST Search**, use NCBI BLAST+ 2.15.0 or later. The release tested
on Apple silicon is 2.17.0+. If you use Homebrew, you can install BLAST+ with
`brew install blast`. Kblast never installs or updates it. Open **Local BLAST
Search** to check your installation. The five search programs (`blastn`,
`blastp`, `blastx`, `tblastn`, `tblastx`) and three utilities (`makeblastdb`,
`blast_formatter`, `blastdbcmd`) must share one folder and version. Settings
labels other compatible builds *not qualified*.

Kblast first uses the folder you chose in **Settings**, then a registered
`kblast` shared Resources record if enabled. With neither, it searches the app's
`PATH`, then `/opt/homebrew/bin`, `/usr/local/bin` and `/usr/local/ncbi/blast/bin`.
If your chosen folder or registered record is unusable, Settings shows the problem.
Use **Choose BLAST+ folder…** on the setup card or in **Settings** to select the
installation's `bin` folder. In Settings, **Search PATH and standard folders**
returns to discovery. The two workspaces
share no queries, databases or results. [Run a local search](docs/user-guide.md#search-your-own-sequences-with-kblast)

## Update

The KBioSuite launcher can tell you when a newer release is out. A check downloads
only a small release notice; the launcher never installs anything.
[Update checks](docs/user-guide.md#update-checks) describes when it checks and what
it sends.

To update, quit the KBioSuite apps, download the new package and open it. It
replaces the apps in `/Applications/KBioSuite`. Your saved runs, settings and
databases are stored separately and survive the update.

Versions 0.8.0 and earlier were installed by dragging a KBioSuite folder. If you
dragged it into the Mac's Applications folder (`/Applications/KBioSuite`), the
package updates it in place. If you put it in the Applications folder inside your
home folder (`~/Applications/KBioSuite`) or anywhere else, the package installs a
separate new copy. Open the new launcher in the Mac's Applications folder
(`/Applications/KBioSuite`), then delete the old folder so that Spotlight finds only
the new apps.

## Uninstall

Delete these items in Finder (press **Cmd+Shift+G** to type a path):

- `/Applications/KBioSuite` for the package-installed apps. macOS may ask for an
  administrator password. A local source build uses `~/Applications/KBioSuite`.
- `~/Library/Application Support/KBioSuite` contains saved Kblast NCBI runs and
  the Local Library under `Kblast/Local/`. It also holds Kannotate databases,
  search caches and checkpoints, Kmatch engines, models, PDB100 and runs, the
  launcher's update-check settings under `Launcher/`, and any shared Resources
  library you set up. This folder can be very large.
- `~/Library/Caches/KBioSuite`: Kmatch's sequence alignments and downloaded public PDB
  data.
- Items whose names start with `org.kbiosuite.` in `~/Library/Preferences`,
  `~/Library/Caches` and `~/Library/WebKit`: app settings and web view data.
- `~/.config/kblast`, if you created it. `~/.ncbi/api_key` only if no other software
  uses it.
- If you built from source, `~/Applications/.KBioSuite-install.json` and
  `~/Applications/.KBioSuite-previous.zip`, the install receipt and a ZIP of the
  previous build. Also delete any folder there whose name starts with
  `.KBioSuite-install-`. Finder hides names that start with a period until you press
  **Cmd+Shift+.** (period).

Kmatch's Boltz-2 setup uses uv, which keeps Python 3.12 in `~/.local/share/uv/python`
and downloaded packages in `~/.cache/uv`. Delete those two folders only if you don't
use uv for anything else. If you set `KBLAST_LOCAL_HOME`, your Local Library is at
that location. Removing it deletes your saved queries and databases. Keep any
exported results you need. Remove Homebrew tools with `brew uninstall hmmer` or
`brew uninstall blast` only if no other app or workflow uses them.

## Build from source

Building the apps yourself gives the same apps, installed in `~/Applications/KBioSuite/`.
It needs about 3 GB of free disk space and an internet connection for the first build,
which downloads Python 3.14 and the packages KBioSuite needs. You will install Apple's
Command Line Tools (or Xcode) and uv. You don't need to install Python yourself.

You type these commands in the **Terminal** app (press **Cmd+Space**, type *Terminal*,
press **Return**). Copy one command at a time, paste it and press **Return**.

**1. Install Apple's Command Line Tools.** These provide Swift, Git and a C compiler.
Skip this step if you have Xcode.

```sh
xcode-select --install
```

**2. Install uv.** [uv](https://docs.astral.sh/uv/) downloads Python and the packages
KBioSuite needs. Run its official installer, then open a new Terminal window:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

If you use Homebrew, `brew install uv` works too.

**3. Download the source.** This creates a `KBioSuite` folder in your home folder.

```sh
cd ~
git clone https://github.com/chasekayrouz/KBioSuite.git
cd KBioSuite
```

**4. Download MMseqs2 for Kstack.** This fetches the pinned MMseqs2 release from
GitHub, checks its checksum and keeps it inside the `KBioSuite` folder.

```sh
./scripts/kstack/setup-mmseqs.sh
```

**5. Build and install.** Quit every KBioSuite app, including any downloaded copy,
then run:

```sh
./scripts/install-local.sh
```

The older command `./scripts/build-install.sh` runs the same installer.

The installer builds the current commit of your local `main` branch. It copies that
commit into a temporary folder in `~/Applications` with its own Python environment.
The first build downloads Python 3.14 (managed by uv, without replacing any other
Python on your Mac). The installer compiles and signs the five apps for this Mac and
checks them. It then starts private test copies of the five apps, so their windows
appear briefly and close by themselves. When every check passes, it installs the
apps in `~/Applications/KBioSuite/` and deletes the temporary folder. A local build is
for your own use: it accepts any Python 3.14 release that uv provides, while the
published download is built with one exact Python release. If a check fails, your
previous installation is left untouched. The source build and the downloaded copy in
`/Applications/KBioSuite` can coexist. Open the intended copy by its path in Finder
if Spotlight shows both.

The installer stops before changing anything when a KBioSuite app is running, when
another installer is running, when the checkout has uncommitted changes or isn't on
`main`, or when the installed version or build is newer. It replaces only a suite
built from source. Quit and move a downloaded copy out of `~/Applications/KBioSuite` first,
or use `--destination` to install the source build in a separate Applications subfolder.
After some failed checks it keeps its temporary folder, whose name starts with
`.KBioSuite-install-`, in `~/Applications` and names it in the message. It won't run
again until you have looked at that folder and deleted it.

Source-built apps need the same [first-time setup](#first-time-setup) as the download.
A launcher built from source checks for updates only when you choose **Check for
Updates…**.

**6. Run the tests (optional).** The full test suite also needs
[Node.js](https://nodejs.org) (`brew install node`) and Xcode, because the Kstack
native tests use XCTest, which the Command Line Tools don't include. The tests use the
checkout's own Python environment. Create or refresh it with `uv sync --locked` first.

```sh
uv sync --locked
./scripts/test.sh
```

To update, run `git pull` and then `./scripts/install-local.sh` again. The installer
keeps a receipt and a ZIP of the previous build beside the apps, as
`~/Applications/.KBioSuite-install.json` and `~/Applications/.KBioSuite-previous.zip`.
Each update stores the build it replaces in that ZIP, so one previous build is kept.
Running the installer again
on the commit that is already installed checks the installation and leaves both files
unchanged. `src/kbiosuite/version.py` is the sole suite
version source: **0.8.1**.

A source checkout also gives command-line versions of the tools (`uv run kblast`,
`uv run kannotate`, `uv run kstack`, `uv run kmatch`). The installer doesn't set up
the checkout's Python environment, so run `uv sync --locked` in the `KBioSuite` folder
before the first command and after each `git pull`. The
[user guide](docs/user-guide.md#command-line-use) has examples.

## Using the apps

The [user guide](docs/user-guide.md) walks through each app step by step. The
[Kblast methods](docs/kblast/methods.md) describe its search settings and output
files, and the [Kstack project format](docs/kstack/project-format.md) documents its
saved HTML projects.

## Privacy

Kannotate, Kstack and Kblast's Local workspace keep your sequences on your Mac.
Kblast's NCBI workspace sends your protein to NCBI. Kmatch folds and searches
on your Mac and sends your sequence elsewhere only if you choose a network
alignment. No app sends
analytics or usage statistics. The launcher can check GitHub for a newer release.

**Kblast**

- **Local BLAST Search** runs BLAST+ with network access denied and usage reporting
  off. No Local query, subject or result leaves the Mac.
- In **NCBI Neighborhood Search**, **Run search** sends your protein sequence to
  NCBI BLAST (`blast.ncbi.nlm.nih.gov`).
- It then requests records for the hits from NCBI E-utilities
  (`eutils.ncbi.nlm.nih.gov`). If you enter a contact email or have configured one,
  Kblast includes it in BLAST and E-utilities requests. A configured API key goes only
  to E-utilities.
- **Open NCBI Protein BLAST** and the RID links open NCBI's website in your browser.

**Kannotate**

- Searches run on your Mac; sequences are never sent anywhere.
- Database setup downloads Pfam from EBI (`ftp.ebi.ac.uk`) and CDD from NCBI
  (`ftp.ncbi.nlm.nih.gov`). Kannotate turns off BLAST+'s usage reporting.

**Kstack** never connects to the internet.

**Kmatch**

- Prediction and structure search run on your Mac; the predictor runs with network
  access blocked.
- **Network-assisted MSA** is off unless you choose it for a run. It sends your
  sequence to the ColabFold MSA service (`api.colabfold.com`).
- **Fetch public PDB details and coordinates** (on by default; you can switch it off)
  sends only the PDB IDs of your hits to RCSB (`data.rcsb.org`) to show protein and
  ligand names. Full-atom 3D alignment export downloads public structure files from
  `files.rcsb.org`. These requests send neither your sequence nor your predicted structure to RCSB. **RCSB ↗**
  links open `www.rcsb.org` in your browser.
- Setup downloads, only when you click a setup button:
  - uv from GitHub (`github.com`);
  - Python 3.12 and the Boltz-2 packages through uv, from GitHub and the Python
    Package Index (`pypi.org`, `files.pythonhosted.org`);
  - Boltz-2 model files from Hugging Face (`huggingface.co`) and Boltz
    (`model-gateway.boltz.bio`);
  - Foldseek from `mmseqs.com` and PDB100 from `foldseek.steineggerlab.workers.dev`;
  - the optional AlphaFold 3 code and its packages from GitHub and the Python Package
    Index.

**KBioSuite launcher**

- After you choose **OK** in its first-run note, the downloaded launcher can check
  automatically at most once every 24 hours. **Check for Updates…** checks when
  you choose it. The four tools don't check for updates.
- Each check requests the public release feed from `github.com` and follows redirects
  only to `github.com` and `release-assets.githubusercontent.com`. It sends the app
  name and version. It uses no cookies, stored credentials or cache and sends no
  telemetry, files or research data. GitHub sees your public IP address.
- **Open Release Page…** opens the release page in your browser, as ordinary browser
  traffic. [Update checks](docs/user-guide.md#update-checks)

Building from source downloads Python and packages through uv (`github.com`,
`pypi.org`, `files.pythonhosted.org`) and MMseqs2 from `github.com`.

## Contributors

OpenAI Codex and Anthropic Claude contributed to the project documentation and
the showcase above.

## License

KBioSuite is released under the [MIT License](LICENSE). Bundled third-party components
keep their own licenses; see [third-party notices](licenses/README.md).
