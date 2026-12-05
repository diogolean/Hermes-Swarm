# Runtime pin

`PIN` records the Hermes CLI that was verified in development and the image digests that were read from Docker Hub. It does not mean the container was started.

`providers.json` is the provider registry from that CLI: canonical name, aliases, and the environment variable names Hermes documents for each provider. It is not a model catalog.

Refresh both files together when you move to a newer Hermes release. Do not add a provider that `python -m master_hermes catalog` cannot show from the new registry.
