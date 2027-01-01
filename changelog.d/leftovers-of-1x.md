### Removed

- `lionagi.migration`, the converter of data saved by 1.x. It stays in 1.x, where it is run before the upgrade.
- `SettingsNotConvertedError` and the warnings about the YAML files of 1.x and the settings of a project, which are not read.
  Without a `settings.toml` no plugin is trusted, so none runs.
- The fields `agents`, `playbooks`, `packs`, `providers` and `hooks_external` of a plugin's manifest, and
  `PluginRegistry.active_agent_profile_files` and `active_playbook_files`. Nothing in 2.0 uses them. A `plugin.toml` with one is
  refused, and the error names it.
- `system_template=` and `system_template_context=` of `Branch`, which did nothing.
- The list of arguments of 1.x that `chat`, `communicate`, `operate`, `run` and `ReAct` refused with a hint. A keyword that an operation does
  not have is an option of the request, whatever its name.
