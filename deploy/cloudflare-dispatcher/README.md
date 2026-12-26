# Configure an independent five-minute scheduler

Use one Worker, one KV namespace and one repository per installation. Copy the default branch into a new GitHub repository without old history or the notification-state branch. Run the repository's empty-history initializer once. Configure and verify the provider and destination before activating production.

Connect the Worker to that repository's main branch in Cloudflare Workers Builds. Set the root directory to deploy/cloudflare-dispatcher and the production deploy command to `node deploy.mjs`. Disable deployments from other branches for this production project.

Under Build variables and secrets add the encrypted build secret WORKER_INSTALLATION_JSON. Its fields are worker (the connected Worker name), namespace (its KV namespace ID), and repository (owner/name). Use a unique Worker and KV namespace for every separate property. The script verifies the checkout before deployment. Temporary configuration supplies the Worker and KV binding. The repository is installed as the runtime Secret TARGET_REPOSITORY.

Under Runtime variables and secrets, create GH_APP_CREDENTIALS (preferred; see below), WATCHDOG_TELEGRAM_BOT_TOKEN and WATCHDOG_TELEGRAM_CHAT_ID (the private administrator chat). During migration retain the current Worker, namespace and chat to preserve existing health history. The GitHub Actions secrets used for resident notifications are independent.

A healthy new installation sends a private setup confirmation. A 20-minute absence of successful GitHub checks and two consecutive failed health assessments trigger an administrator alert. When checks resume, the Worker sends a recovery notice. An unavailable Cloudflare Worker cannot report its own failure.

## GitHub App authentication

Create a private GitHub App with repository Actions read/write and Metadata read-only. Install it only on the target repository. Generate its private key. Store one encrypted runtime secret named GH_APP_CREDENTIALS as JSON with string fields appId, installationId, repositoryId, repository (owner/name) and privateKey (the original PEM, encoded as a JSON string). Use the installation's actual repository ID and the same repository as TARGET_REPOSITORY. Never store credentials in repository files, logs or KV.

Each Cron invocation signs a short-lived JWT and requests one installation token restricted to that repository ID and Actions write. The same token serves dispatch and watchdog reads. No token is persisted. The credential is renewed automatically on the next Cron invocation. A configured but invalid App secret fails closed; dispatch does not fall back to the PAT. Public watchdog reads may still run. A successful dispatch logs the authentication mode without logging credentials.

For a staged migration, deploy this code with the existing GH_WORKFLOW_TOKEN first. Then add GH_APP_CREDENTIALS in the Worker runtime settings. Verify successful GitHub App dispatch and the controller heartbeat over multiple scheduled invocations. Only then remove the legacy runtime secret and revoke the old PAT. The PAT is used only while the App secret is absent. If the App is revoked or its key is compromised, replace the key securely.
