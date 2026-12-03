### Added

- A GitHub-triggered schedule takes `"once_per_head": true` in its `github_filter` to run at
  most once per pull request head commit. A comment, label or title edit moves the PR's
  `updated_at` and used to fire the action again on a commit it had already run on; with the
  key set, only a head the schedule has not run on fires. A run that started and then failed
  counts; a run refused before its process started does not. The match reads run history, so
  a head whose runs were pruned by retention (`LIONAGI_STUDIO_PRUNE_KEEP_DAYS`) can fire
  again. The key is refused together with `"event": "pr_merged"`.
