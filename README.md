<p align="center">
  <img src="assets/branding/coragent.svg" alt="CoRAgent logo" width="180" height="180">
</p>

# CoRAgent

[English](README.md) | [简体中文](README.zh-CN.md)

CoRAgent (Computational Research Agent) is an AI research assistant that helps plan studies, run calculations,
analyze results, and write reports with traceable evidence. Its skills cover
computational chemistry: molecular structures, transition-state searches,
reaction paths, and energy comparisons. Research notes and results stay in a
workspace so you can return to a study and continue where you left off.

## What it does

- Select methods, prepare inputs, and run tasks locally or on configured remote compute platforms.
- Analyze structures, frequencies, and reaction paths; record conclusions, evidence, and open questions.
- Turn calculation results into reports with molecular images, data tables, and energy plots.
- Work in the terminal, connect to the same workspace with CoRHub, or browse research records with optional CoRAgent Web.

Set up the scientific software and execution environments for your calculations
with the [Scientific operations guide](docs/SCIENTIFIC_CAPABILITIES_OPERATIONS.md).
You can start research tasks and maintain notes without a compute platform, email,
or online name resolver. Select a platform when the task first needs calculation.
Qrun queues and PubChem/OPSIN access require explicit configuration.

## Install

On Linux with systemd, prepare Git, Python 3.11+, Node.js 22.19+, Conda/Mamba,
`rg` (ripgrep), `fd` (or `fdfind`), and model credentials, then run:

```bash
git clone https://github.com/iawnix/coragent.git
cd coragent
./install.sh
```

For non-interactive installation, prepare private files using the templates in `config/`, then run:

```bash
./install.sh --source local --config "$HOME/soft/coragent/config/config.toml" \
  --non-interactive --yes
```

See [Installation and Operations](docs/INSTALLATION.md) for model configuration,
remote compute, phone connections, and service management.

## Start a study

Open a workspace:

```bash
./coragent --workspace reaction-study
```

Describe your research question, available materials, and desired results in the
terminal. To continue the latest conversation later:

```bash
./coragent --workspace reaction-study -c
```

The installer configures the workspace service. See [Terminal](docs/TERMINAL.md)
for session controls and [CoRAgent Link](docs/CORAGENT_LINK.md) for phone access.
Other agents can submit work, track progress and retrieve results through
`coragent agent`; see [Agent delegation](docs/AGENT_DELEGATION.md).

## Documentation

- [Documentation index](docs/README.md)
- [Skill catalog and loading language](skills/README.md)
- [Scientific and remote execution](docs/SCIENTIFIC_CAPABILITIES_OPERATIONS.md)
- [Implemented chemistry capabilities and limits](packs/chemical/skills/validation-energetics/references/capabilities.md)
- [Model compatibility](docs/MODEL_COMPATIBILITY.md)
- [Architecture](docs/ARCHITECTURE.md) ([简体中文](docs/ARCHITECTURE.zh-CN.md)) and [Maintainer guide](docs/MAINTAINER_GUIDE.md)

## Development

See [source ownership](docs/SOURCE_LAYOUT.md) for directory responsibilities, dependency boundaries and release ownership.

From the source checkout:

```bash
python3 tools/test/runner.py list
python3 tools/test/runner.py fast -- -q
npm run lint:public
npm run lint:skills
```

Keep test environments, caches, and evidence in the private local `local_debug/`
directory, excluded from commits and packages. See the [Maintainer guide](docs/MAINTAINER_GUIDE.md)
for test preparation and complete checks.

## Uninstall

```bash
./uninstall.sh
```

The uninstaller asks whether to retain workspaces, sessions, configuration, and managed runtimes.

## Community and license

- [Contributing](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Changelog](CHANGELOG.md)

Project source is licensed under [Apache License 2.0](LICENSE). Consult the licenses
provided with third-party dependencies, Pi source, scientific software, and bundled assets for their terms.
