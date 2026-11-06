# Run the CLI from the venv, not via `uv run`: uv run holds the uv cache lock,
# which would block `uv cache prune` inside the cleanup.
SYSTEM := .venv/bin/system

.PHONY: collect cleanup postgres pyversions space projects audit repos hosts secrets hooks push

collect:
	$(SYSTEM) collect

cleanup:
	$(SYSTEM) cleanup --apply

postgres:
	$(SYSTEM) postgres

pyversions:
	$(SYSTEM) pyversions

space:
	$(SYSTEM) space

projects:
	$(SYSTEM) projects

audit:
	$(SYSTEM) projects --audit

repos:
	$(SYSTEM) repos

hosts:
	$(SYSTEM) hosts

# Secrets in this repo: committed history, uncommitted changes and untracked files.
# (All projects: make audit.)
secrets:
	gitleaks git --redact --no-banner .
	gitleaks git --pre-commit --redact --no-banner .
	@git ls-files --others --exclude-standard -z | xargs -0 -r -n1 gitleaks dir --redact --no-banner --log-level error

# Use the versioned hooks in .githooks (gitleaks on commit and push). Once per clone.
hooks:
	git config core.hooksPath .githooks

# origin (GitLab, the default for `git push`) and the GitHub mirror.
# The secret scan runs first: a secret pushed to the mirror is public.
push: secrets
	git push origin main
	git push github main
