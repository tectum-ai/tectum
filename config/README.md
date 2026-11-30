# config/

`tectum.yaml` lives here (gitignored). Create it with `./tectum init`, or:

    cp tectum.example.yaml config/tectum.yaml

Compose mounts this **directory** into core, not the file. Editors and `sed -i` replace
a file rather than rewrite it; a single-file mount would keep showing the old one.
Core re-reads the file whenever it changes and modules pick the change up through core.

Set `TECTUM_CONFIG_DIR` to keep the directory somewhere else.

The fetch containers mount this directory read-only at `/etc/tectum` as well, so
`fetch.bias_labels` can name a local label file here (e.g. `bias_labels.local.json`,
mode 0644). `*.json` files here are gitignored.
