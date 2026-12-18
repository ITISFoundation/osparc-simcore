---
description: "Use when editing charts/simcore-service: keep templates, values.yaml and values.schema.json in step, and run the helm unittest and lint targets."
applyTo: 'charts/simcore-service/**'
---

# Simcore chart instructions

- Changes in `templates/` must be tested/covered in `tests/*_test.yaml`
- Changes in `values.yaml` must be reflected in `values.schema.json`
- Validate with `make -C k8s helm-unittest`, `make -C k8s helmfile-lint` and
  `make -C k8s helmfile-template`
