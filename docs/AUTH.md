# Authentication for private repositories

Salamanda itself never stores a GitHub token in `config.toml` or task files. Git fetch/push uses the normal Git credential configuration of the Linux user running the daemon.

## Recommended HTTPS setup for an interactive server account

Run these commands as the **same unprivileged Linux user** that will run the Salamanda systemd service:

```bash
gh auth login --git-protocol https
gh auth setup-git
gh auth status
```

Then verify each private repository before starting Salamanda:

```bash
git ls-remote https://github.com/nguyen1234asdasd/telehub.git HEAD
git ls-remote https://github.com/nguyen1234asdasd/AI-comment.git HEAD
```

Repeat for the configured repositories. If `git ls-remote` works non-interactively for the service user, Salamanda can use the same credential helper for clone/fetch/push.

## Rules

- Do not put PATs, passwords, SSH private keys, or OAuth tokens in `config.toml`, `.agent/tasks/`, prompts, or result manifests.
- Do not run the service as root.
- The credential must have access only to repositories the controller actually needs.
- Prefer a dedicated automation identity/GitHub App for a long-lived production deployment; rotate/revoke credentials independently of task data.
- If you use SSH instead of HTTPS, change each repo URL to `git@github.com:OWNER/REPO.git` and verify `ssh -T git@github.com` / `git ls-remote` as the service user before starting the daemon.

## systemd identity

`scripts/install_systemd.sh` defaults the service user to the shell user that runs the installer. Therefore authenticate Git as that same user before enabling production work.
