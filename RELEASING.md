# Releasing

Order: GitHub, then the Kaggle dataset, then the notebook, which refers to the other two.

## 1. Before you publish

```bash
ruff check . && ruff format --check . && pytest
python kaggle/build.py --run          # rebuilds the dataset files and runs the notebook
git status --ignored --short          # .env and targets.env must be listed with "!!"
```

## 2. GitHub

Needs the [GitHub CLI](https://cli.github.com), signed in with `gh auth login`.

```bash
git init -b main
git add .
git commit -m "Cloud GIS Monitor 1.0.0"
gh repo create cloud-gis-monitor --public --source . --push \
  --description "Health, backup and incident monitor for PostGIS, OGC, ArcGIS and tile services, with a live map"
gh repo edit --add-topic gis,postgis,fastapi,monitoring,docker-compose,maplibre,prometheus,ogc-api,arcgis,backup
gh run watch                          # wait for CI: lint, tests, image build, smoke test
```

When CI has passed:

```bash
git tag v1.0.0 && git push origin v1.0.0
gh release create v1.0.0 --generate-notes
```

Optional: publish the images, so that others need not build them.

```bash
gh auth refresh -s write:packages
gh auth token | docker login ghcr.io -u saeedkhanzeerak --password-stdin
GISMON_VERSION=1.0.0 docker compose build
for image in gismon-app gismon-db; do
  docker tag "$image:1.0.0" "ghcr.io/saeedkhanzeerak/$image:1.0.0"
  docker push "ghcr.io/saeedkhanzeerak/$image:1.0.0"
done
```

## 3. Kaggle

Needs `pip install kaggle`, and an API token from <https://www.kaggle.com/settings> saved as
`~/.kaggle/kaggle.json` (then `chmod 600` it).

```bash
# Dataset. Without --public it stays private, so you can look at it first.
kaggle datasets create -p kaggle/dataset --public
kaggle datasets status muhammadsaeedakhtar/simulated-gis-fleet-telemetry     # wait for "ready"

# Notebook. It starts private, because "is_private" is true in kernel-metadata.json.
kaggle kernels push -p kaggle
kaggle kernels status muhammadsaeedakhtar/gis-fleet-telemetry-anomalies-and-sla
```

When the run is complete, read the notebook on Kaggle. Then set `"is_private": false` in
`kaggle/kernel-metadata.json` and push again, or change it under *Share* on the page.

On the dataset page, add a cover image, and set the update frequency to *Never* under *Metadata*.

## Later versions

```bash
kaggle datasets version -p kaggle/dataset -m "What changed"
kaggle kernels push -p kaggle
```

Change the version in `pyproject.toml` and `src/gismon/__init__.py`, and update the dependencies with:

```bash
uv pip compile --universal --python-version 3.12 --generate-hashes --upgrade pyproject.toml -o requirements.lock
```
