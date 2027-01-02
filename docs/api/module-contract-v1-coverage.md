# External module contract v1: coverage

Each element of the [contract](module-contract-v1.md) maps to the test of the
ameesh CI that fails when that element breaks
([#7665 / #5857](https://github.com/manaty/ameesh/issues/5857)). The frozen
baseline is [module-contract-v1.surface.json](module-contract-v1.surface.json);
the witnesses are the [contract-witness](../../examples/modules/contract-witness)
distribution (outside `src/`, imports neither ameesh nor `tests`), the
[public-fixture-witness](../../examples/fixtures/public-fixture-witness)
distribution (outside `src/`, imports only `ameesh.public.*` and the standard
library, never `tests.support`) and the
[module-connector bench](../../tests/fixtures/module_connector_bench)
distribution (copied outside the checkout, imports only
`ameesh.public.connectors` and the standard library).
`tests.test_7665_module_contract.CoverageTableTest` checks that every element
has exactly one row and that every cited test exists.

The surface freezes the latest contract revision; its baseline commit stays the
revision 1.0 comparison point, and the elements that every later revision adds
are listed here (revision 1.4 adds no name). The comparison is
additive-compatible, as the contract's compatibility rule states:

- HTTP: every schema is flattened per field (type, `const`, `enum`, bounds,
  `pattern`, `format`, `required`, `additionalProperties`), for parameters,
  request bodies and every declared response. An input may only widen: no field
  removed, no value refused that was accepted, nothing newly required. An output
  may only narrow: no field removed or no longer required, no other type,
  constant or bound. An added output field or enumeration value is compatible,
  since a consumer reads an unknown one as unknown.
- CLI: the options of each command's `--help` equal the frozen ones. A removed
  option is a break. An added one is compatible, but it has to be listed in the
  surface when it ships.
- Module interface: frozen record fields are required, and added ones are
  compatible. A frozen call signature keeps every parameter, its position, its
  kind and its default, and an added parameter has a default.

| Element | Tests |
| --- | --- |
| `compatibility` | `tests.test_7665_module_contract.CompatibilityTest` |
| `cli:ameesh --version` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options` |
| `cli:ameesh modules` | `tests.test_7665_module_contract.CliContractTest.test_modules_json_describes_the_installed_witness`, `tests.test_7665_module_contract.CliContractTest.test_a_reserved_or_mismatched_entry_point_is_refused` |
| `cli:ameesh module` | `tests.test_7665_module_contract.CliContractTest.test_module_list_is_reserved_installation_evidence`, `tests.test_7665_module_contract.CliContractTest.test_module_help_runs_without_a_database_and_dispatch_needs_one`, `tests.test_7665_module_contract.StoreAndViewsTest.test_activation_dispatch_and_named_store_operations` |
| `cli:ameesh canon check` | `tests.test_7665_module_contract.CliContractTest.test_canon_selection_validates_the_witness_options` |
| `cli:ameesh canon refuse` | `tests.test_8340_canon_refusal.RefusalTest.test_the_cli_records_a_refusal_and_canon_check_sees_it`, `tests.test_8340_canon_refusal.RefusalTest.test_the_same_refusal_is_idempotent`, `tests.test_8340_canon_refusal.RefusalTest.test_a_successful_sync_replaces_the_refusal`, `tests.test_8340_canon_refusal.RefusalTest.test_the_refusal_blocks_claims_until_a_new_sync`, `tests.test_8340_canon_refusal.RefusalTest.test_a_secret_or_unreadable_reason_is_refused_and_not_stored`, `tests.test_8340_canon_refusal.RefusalTest.test_the_cli_refuses_a_secret_without_echoing_it` |
| `cli:ameesh canon sync` | `tests.test_7665_module_contract.StoreAndViewsTest.test_activation_dispatch_and_named_store_operations` |
| `cli:ameesh canon snapshot` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_7669_canon_snapshot.SnapshotContract` |
| `cli:ameesh turn current` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_l2894_turn_context` |
| `cli:ameesh turn observe` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_l2894_turn_observe` |
| `cli:ameesh agent observe` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_7670_agent_observation.AgentObservationTest.test_cli_and_http_use_the_builder`, `tests.test_10247_agent_observations.BatchObservationTest.test_cli_and_http_batch_share_the_builder` |
| `cli:ameesh accounts profiles` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_8337_account_profiles.PublicProfilesTest.test_cli_json_needs_no_database_and_carries_no_secret`, `tests.test_8337_account_profiles.PublicProfilesTest.test_every_declared_profile_is_listed_sorted_and_redacted`, `tests.test_8337_account_profiles.PublicProfilesTest.test_an_unreadable_profile_is_reported_without_breaking_the_list` |
| `cli:ameesh reservations` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_8343_account_reservations.AccountReservationsTest.test_cli_and_http_are_one_document`, `tests.test_8343_account_reservations.AccountReservationsTest.test_several_reservations_are_sorted_bounded_and_aged`, `tests.test_8343_account_reservations.AccountReservationsTest.test_unreadable_row_is_signalled_and_never_breaks_json` |
| `cli:ameesh budget account` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_10249_account_budget.AccountBudgetReadTest.test_envelope_carries_amount_zone_day_and_remaining`, `tests.test_10249_account_budget.AccountBudgetReadTest.test_an_unknown_or_envelope_less_account_is_never_zero`, `tests.test_10249_account_budget.AccountBudgetReadTest.test_an_unreadable_row_is_a_closed_invalid_envelope`, `tests.test_10249_account_budget.AccountBudgetReadTest.test_a_dst_day_keeps_the_envelopes_own_bounds`, `tests.test_10249_account_budget.AccountBudgetReadTest.test_the_read_neither_opens_settles_nor_releases`, `tests.test_10249_account_budget.AccountBudgetReadTest.test_no_spend_key_or_secret_is_selected`, `tests.test_10249_account_budget.AccountBudgetReadTest.test_cli_and_http_are_one_document` |
| `cli:ameesh prices` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_8338_prices.PriceScheduleTest.test_defaults_without_file`, `tests.test_8338_prices.PriceScheduleTest.test_local_file_overrides_and_is_dated`, `tests.test_8338_prices.PriceScheduleTest.test_unreadable_or_malformed_file_is_signalled_not_fatal`, `tests.test_8338_prices.PriceScheduleTest.test_unknown_family_never_prices_at_zero`, `tests.test_8338_prices.PriceScheduleTest.test_invalid_entries_are_counted_never_copied`, `tests.test_8338_prices.PriceScheduleTest.test_cli_json_needs_no_database_and_carries_no_secret` |
| `cli:ameesh capabilities` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_11795_requires_capabilities.CapabilitiesTest.test_document_shape_is_versioned_sorted_and_deterministic`, `tests.test_11795_requires_capabilities.CapabilitiesTest.test_cli_json_needs_no_database_and_text_runs` |
| `cli:ameesh list` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_7675_deferral.PublicViewsTest.test_list_json_carries_the_same_block` |
| `cli:ameesh show` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_7675_deferral.PublicViewsTest.test_show_json_carries_the_block` |
| `cli:ameesh migrate` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_migrations_additives`, `tests.test_8339_migrate_dry_run_json.MigrateDryRunJsonTest` |
| `cli:ameesh action propose` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options` |
| `cli:ameesh action approve` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options` |
| `cli:ameesh action execute` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options` |
| `cli:ameesh action reconcile` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options` |
| `cli:agent-runner` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options`, `tests.test_3925_admission_dynamique` |
| `cli:agent-mail send` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options` |
| `cli:agent-mail show` | `tests.test_7665_module_contract.CliContractTest.test_the_help_documents_exactly_the_frozen_options` |
| `http:discovery` | `tests.test_7665_module_contract.HttpContractTest.test_discovery_then_openapi_without_a_token`, `tests.test_l84_serve.DefencesTest.test_discovery_and_openapi_without_token` |
| `http:operations` | `tests.test_7665_module_contract.CompatibilityTest.test_the_served_openapi_keeps_every_baseline_operation`, `tests.test_7665_module_contract.HttpContractTest.test_discovery_then_openapi_without_a_token` |
| `http:authentication` | `tests.test_7665_module_contract.HttpContractTest.test_every_other_documented_path_requires_the_token`, `tests.test_l84_serve.DefencesTest.test_token_required_and_compared` |
| `http:schemas` | `tests.test_7665_module_contract.CompatibilityTest.test_the_comparator_tells_additions_from_breaks`, `tests.test_7665_module_contract.HttpContractTest.test_an_authenticated_read_answers_its_documented_schema`, `tests.test_l84_serve.OpenApiTest.test_every_route_documented_with_its_schema`, `tests.test_l84_serve.ServePgTest.test_every_route_answers_in_line_with_its_schema` |
| `http:agent-observation` | `tests.test_7665_module_contract.CompatibilityTest.test_the_served_openapi_keeps_every_baseline_operation`, `tests.test_7665_module_contract.HttpContractTest.test_every_other_documented_path_requires_the_token`, `tests.test_7670_agent_observation.AgentObservationTest.test_cli_and_http_use_the_builder` |
| `http:idempotency` | `tests.test_l87_serve_actions.GuardsTest.test_one_idempotency_key_required`, `tests.test_l87c_alert_ack.AcknowledgementTest.test_idempotent_and_durable_with_actor_and_principal` |
| `http:events` | `tests.test_l85_events.StreamPgTest.test_without_last_event_id_only_new_events`, `tests.test_l85_events.StreamPgTest.test_reset_when_events_were_lost`, `tests.test_l85_events.StreamPgTest.test_delayed_is_observable_while_a_transaction_holds_events` |
| `module:name_pattern` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_names_follow_the_published_pattern` |
| `module:reserved_names` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_names_follow_the_published_pattern`, `tests.test_7665_module_contract.CliContractTest.test_a_reserved_or_mismatched_entry_point_is_refused` |
| `module:descriptor_keys` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_descriptor_keys_and_options` |
| `module:capabilities` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_capabilities_are_the_published_names_and_are_checked` |
| `module:callbacks` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_callbacks_keep_their_calling_convention`, `tests.test_7665_module_contract.StoreAndViewsTest.test_activation_dispatch_and_named_store_operations` |
| `module:discover` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_discover_signature_and_registry_record`, `tests.test_7665_module_contract.ModuleInterfaceTest.test_the_interface_comparators_tell_additions_from_breaks` |
| `module:registry` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_discover_signature_and_registry_record` |
| `module:record_fields` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_discover_signature_and_registry_record`, `tests.test_7665_module_contract.CliContractTest.test_modules_json_describes_the_installed_witness`, `tests.test_7665_module_contract.ModuleInterfaceTest.test_the_interface_comparators_tell_additions_from_breaks` |
| `module:storage_attributes` | `tests.test_7665_module_contract.ModuleStorageContractTest.test_the_frozen_storage_attributes_are_the_module_declaration`, `tests.test_7649_schema_modules.DeclarationTest.test_declaration_reads_schema_migrations_and_requires` |
| `module:selection_scopes` | `tests.test_7665_module_contract.CliContractTest.test_canon_selection_validates_the_witness_options`, `tests.test_7665_module_contract.CliContractTest.test_the_bare_profile_keeps_installed_entry_points_only`, `tests.test_l98_modules_activation.ActivationStorageTest.test_sync_stores_the_resolved_rows_and_active_reads_them` |
| `module:store_operations` | `tests.test_7665_module_contract.ModuleInterfaceTest.test_store_named_operations_keep_their_signatures`, `tests.test_7665_module_contract.StoreAndViewsTest.test_activation_dispatch_and_named_store_operations`, `tests.test_7665_module_contract.ModuleInterfaceTest.test_the_interface_comparators_tell_additions_from_breaks` |
| `runner:agents-file` | `tests.test_3925_admission_dynamique` |
| `runner:turn-context` | `tests.test_l2894_turn_context` |
| `runner:turn-observation` | `tests.test_l2894_turn_observe`, `tests.test_l84_serve` |
| `canon:session-policy` | `tests.test_7665_module_contract.CanonPolicyContractTest.test_the_frozen_session_keys_are_the_declared_policy`, `tests.test_7674_politique_declarative.DeclaredPolicyCardTest.test_politique_lue_et_serialisee` |
| `canon:resource-policy` | `tests.test_7665_module_contract.CanonPolicyContractTest.test_the_frozen_resource_keys_are_native_thresholds`, `tests.test_7675_qualification.PressureTest.test_cpu_used_is_the_contoso_cpu_gate_and_needs_the_new_key`, `tests.test_7675_qualification.PressureTest.test_throttled_periods_and_wall_time_are_distinct_and_both_kept`, `tests.test_7675_qualification.PressureTest.test_the_new_keys_accept_fractions_like_the_other_ceilings` |
| `deferral` | `tests.test_7665_module_contract.DeferralContractTest.test_the_frozen_block_shape_and_closed_enums`, `tests.test_7675_deferral.MappingTest.test_the_block_validates_against_the_public_schema`, `tests.test_7675_deferral.PublicViewsTest.test_show_json_carries_the_block`, `tests.test_7675_deferral.PublicViewsTest.test_list_json_carries_the_same_block` |
| `python:connectors` | `tests.test_7665_module_contract.PythonConnectorsContractTest.test_the_public_surface_reexports_the_gate_protocol`, `tests.test_7665_module_contract.PythonConnectorsContractTest.test_the_public_outcome_constructors_are_frozen`, `tests.test_7665_module_contract.PythonConnectorsContractTest.test_the_value_objects_keep_their_frozen_fields`, `tests.test_7665_module_contract.PythonConnectorsContractTest.test_the_published_constants_states_and_error_codes_are_frozen`, `tests.test_7665_module_contract.PythonConnectorsContractTest.test_the_declaration_attribute_and_closed_outcome_vocabulary`, `tests.test_7665_module_contract.PythonConnectorsContractTest.test_the_served_contract_version_is_frozen`, `tests.test_7628_module_connectors.PublicConnectorDeclarationTest.test_a_public_declaration_is_discovered`, `tests.test_7628_module_connectors.PublicConnectorDeclarationTest.test_an_invalid_public_declaration_is_refused`, `tests.test_7628_module_connectors.PublicConnectorDeclarationTest.test_the_bench_distribution_imports_only_the_public_surface` |
| `python:mail` | `tests.test_7665_module_contract.PythonMailContractTest.test_the_public_mail_signatures_are_frozen`, `tests.test_7665_module_contract.PythonMailContractTest.test_the_value_objects_keep_their_frozen_fields`, `tests.test_7665_module_contract.PythonMailContractTest.test_the_published_bounds_enums_and_errors_are_frozen`, `tests.test_7665_module_contract.PythonMailContractTest.test_the_served_contract_version_is_frozen`, `tests.test_7671_mail_contract.ContractSurfaceTest.test_version_and_exported_surface`, `tests.test_7671_mail_contract.BatchTest.test_a_batch_is_bounded_before_any_deposit`, `tests.test_7671_mail_contract.HistoryTest.test_cursor_is_bounded_and_stable_under_new_mail`, `tests.test_7706_mail_contract.ReservedActorTest.test_core_sender_identities_are_refused_before_deposit`, `tests.test_7672_pending_reply_contract.ContractSurfaceTest.test_version_and_exported_surface`, `tests.test_7672_pending_reply_contract.ContractSurfaceTest.test_values_are_json_ready`, `tests.test_7672_pending_reply_contract.PendingTest.test_pending_lists_the_current_turn_request`, `tests.test_7672_pending_reply_contract.ReplyTest.test_reply_is_correlated_addressed_and_inherits_the_lot`, `tests.test_7672_pending_reply_contract.ReplyTest.test_another_body_or_payload_is_a_deterministic_conflict`, `tests.test_7672_pending_reply_contract.ConcurrencyTest.test_concurrent_identical_replies_make_one_durable_row`, `tests.test_7673_interrupted_requeue.RequeueContractTest.test_requeued_request_is_no_longer_pending_and_refuses_a_late_reply`, `tests.test_10245_mail_readability.ReadabilityPredicateTest.test_the_predicate_matches_the_core_on_the_same_bodies`, `tests.test_10245_mail_readability.ReadabilityPredicateTest.test_the_predicate_is_pure_and_never_echoes_the_body`, `tests.test_10245_mail_readability.ReadabilityPredicateTest.test_the_input_is_bounded_by_max_body_bytes`, `tests.test_10245_mail_readability.ReadabilityPredicateTest.test_a_non_string_is_not_a_readable_body`, `tests.test_10245_mail_readability.ReadabilityPredicateTest.test_edge_cc_whitespace_is_trimmed_like_a_submission`, `tests.test_10245_mail_readability.SubmitAuthorityTest.test_submit_still_refuses_every_unreadable_body`, `tests.test_10245_mail_readability.SubmitAuthorityTest.test_submit_accepts_the_readable_bodies`, `tests.test_10245_mail_readability.SubmitAuthorityTest.test_submit_accepts_the_edge_trimmed_body_the_predicate_passes` |
| `python:connect` | `tests.test_7665_module_contract.PythonDatabaseContractTest.test_the_public_connect_signature_is_frozen`, `tests.test_7665_module_contract.PythonDatabaseContractTest.test_the_published_error_codes_are_frozen`, `tests.test_7665_module_contract.PythonDatabaseContractTest.test_the_served_contract_version_is_frozen`, `tests.test_8333_public_connect.PublicConnectBoundaryTest`, `tests.test_8333_public_connect.PublicConnectDatabaseTest`, `tests.test_8333_public_connect.DeliberateBreakTest` |
| `python:cost` | `tests.test_10251_public_cost_price.SurfaceTest`, `tests.test_10251_public_cost_price.EqualityTest`, `tests.test_10251_public_cost_price.PurityTest` ([#10251 / #7343](https://github.com/manaty/ameesh/issues/7343)) |
| `python:accounting` | `tests.test_10250_public_accounting.SurfaceTest`, `tests.test_10250_public_accounting.AccountingDatabaseTest` ([#10250 / #7346](https://github.com/manaty/ameesh/issues/7346)) |
| `python:agents` | `tests.test_10247_agent_observations.PublicObservationTest` — export and error codes, common observation error base of the storage refusal (`ObservationError` and `ameesh.public.database.UnsupportedStorage`), same document as the CLI, one read-only transaction, refusals before any read, mediated connection, redacted whole failure, no secret, canon grammar of the declared policy (`0.0`, empty `session_policy`). |
| `python:people` | `tests.test_10246_public_people.AvatarContractTest` — admission, absent and retired registry entries, absent and duplicate avatars, unreadable canon and registry, invalid humans, canon human-id grammar and redaction. |
| `python:fixture` | `tests.test_7665_module_contract.PythonFixtureContractTest.test_the_public_fixture_signatures_and_constants_are_frozen`, `tests.test_7665_module_contract.PythonFixtureContractTest.test_the_published_error_codes_are_frozen`, `tests.test_7665_module_contract.PythonFixtureContractTest.test_the_served_contract_version_is_frozen`, `tests.test_7665_module_contract.PythonFixtureContractTest.test_the_external_fixture_witness_is_its_own_distribution`, `tests.test_7701_public_fixture.DatabaseNameTest`, `tests.test_7701_public_fixture.FixtureBoundaryTest`, `tests.test_7701_public_fixture.WitnessBoundaryTest`, `tests.test_7701_public_fixture.DeliberateBreakTest`, `tests.test_8341_fixture_states.StateBoundaryTest`, `tests.test_8341_fixture_states.StateBoundaryTest.test_account_budget_refuses_bad_input_before_any_write`, `tests.test_10058_fixture_process_lot.ProcessLotBoundaryTest`, `tests.test_10104_fixture_reservation_kept.KeptBoundaryTest`, `tests.test_10234_fixture_attach.AttachBoundaryTest`, `tests.test_10234_fixture_attach.RestoredWitnessBoundaryTest` |
| `view:agent_mesh_overview` | `tests.test_7665_module_contract.StoreAndViewsTest.test_named_views_keep_their_admitted_columns`, `tests.test_cluster.ContratDesColonnesTest` |
| `view:mesh_keys` | `tests.test_7665_module_contract.StoreAndViewsTest.test_named_views_keep_their_admitted_columns`, `tests.test_cluster.ContratDesColonnesTest` |
| `view:mesh_approvals_status` | `tests.test_7665_module_contract.StoreAndViewsTest.test_named_views_keep_their_admitted_columns`, `tests.test_cluster.ContratDesColonnesTest` |
| `fixture` | `tests.test_7701_public_fixture.FixtureDatabaseTest.test_the_external_witness_qualifies_through_the_public_fixture`, `tests.test_7701_public_fixture.WitnessBoundaryTest`, `tests.test_7701_public_fixture.FixtureBoundaryTest`, `tests.test_8341_fixture_states.FixtureStatesDatabaseTest`, `tests.test_10058_fixture_process_lot.ProcessLotDatabaseTest`, `tests.test_10058_fixture_process_lot.ProcessLotTeardownTest`, `tests.test_10104_fixture_reservation_kept.KeptDatabaseTest`, `tests.test_10234_fixture_attach.RestoredWitnessTest` ([#7701 / #5902](https://github.com/manaty/ameesh/issues/5902), [#8341 / #6581](https://github.com/manaty/ameesh/issues/6581), [#10058 / #7299](https://github.com/manaty/ameesh/issues/7299), [#10104 / #7313](https://github.com/manaty/ameesh/issues/7313), [#10234 / #7334](https://github.com/manaty/ameesh/issues/7334)) |
| `stable-pin` | `tests.test_7666_stable_channel.StableChannelTest.test_witness_moves_from_one_stable_to_the_next_by_its_pin_alone`, `tests.test_7666_stable_channel.StableChannelTest.test_verify_refuses_an_edited_pin_or_another_installation` ([#7666 / #5858](https://github.com/manaty/ameesh/issues/5858)) |

The 1.1 elements (E1a snapshot, E1b observation), the 1.2 elements (module
schema/migrations, E2a mail, E3a session policy, E3b bounded deferral) and the
1.3 elements (E2b pending requests and correlated replies) are frozen in the
same surface and have their rows above (mapping,
[Contoso public contract](../design/contoso-public-contract-mapping.md)). Revision 1.4
(E2c, #7673) adds no name; its witness joins the `python:mail` row. Revision 1.5
(F2, #7701) adds the public fixture; its external witness and the deliberate
break join the `python:fixture` and `fixture` rows. Revision 1.6 (#6573) adds
the public production connection; its external witness joins the same
`python:connect` row, and the deliberate break of the frozen surface is cited
there too. Revision 1.7 (#8341) adds the fixture's agent qualification states;
their refusals join the `python:fixture` row, and the database test of every
state and the external witness's two states join the `fixture` row. Revision
1.8 (#8342) adds the public action-connector surface; its frozen protocol,
declaration and invalid-refusal witnesses join the `python:connectors` row,
together with the public-only module-connector bench. Revision 1.9 (#8337)
adds `ameesh accounts profiles`; its redaction and refusal witnesses join the
`cli:ameesh accounts profiles` row. Revision 1.10 (#8339) adds the
`ameesh migrate --dry-run --json` report; its option is frozen by the
`cli:ameesh migrate` help witness and its fields and exit codes join that row.
Revision 1.11 (#8343) adds `ameesh reservations` and
`GET /api/v1/reservations`; its ordering, bounding, unknown-agent,
expired-kept, timezone-day-boundary, unreadable-row and no-secret witnesses
join the `cli:ameesh reservations` row, and the route's schema and
shared-serialisation witnesses are already exercised by the `http:schemas`
row and
`tests.test_8343_account_reservations.AccountReservationsTest.test_cli_and_http_are_one_document`.
Revision 1.12 (#8340) adds the public canon-refusal CLI and no Python name; its
recording, idempotence, replacement, claim-blocking and secret-refusal
witnesses join the `cli:ameesh canon refuse` row.
Revision 1.13 (#8338) adds `ameesh prices` and no Python name; its default,
local-file, unreadable-file, unknown-family and no-secret witnesses join the
`cli:ameesh prices` row.
The #10249 lot adds `ameesh budget account BILLING_ACCOUNT` and
`GET /api/v1/budget/accounts/{account}`: the amount, zone, calendar day, DST,
unknown-account, no-envelope, invalid-envelope, read-only and no-secret
witnesses join the `cli:ameesh budget account` row; the route's schema and
shared serialisation are exercised by the `http:schemas` row and
`tests.test_10249_account_budget.AccountBudgetReadTest.test_cli_and_http_are_one_document`.
The #10058 Process-lot preparation (`Fixture.process_lot`, constant
`PROCESS_LOT_SCHEMA`) joins the same two rows: its refusals before any
database join `python:fixture`; the documented sequence, the prepared stage
with its refusal, transition and replay, the unchanged transfer refusal and
the teardown join `fixture`, with the external witness's `process_lot` check.
The #10234 attachment of a restored database (`Fixture.attach`, constant
`ATTACH_SCHEMA`) joins the same two rows: its refusals before any connection
and the absence of any create, migrate or drop join `python:fixture`; the
external restored-database witness (non-public schema and marker, bounded
runner pass with a mail receipt and a lease, intact database after `close()`,
absent schema, incompatible-writer refusal) joins `fixture`.
The #10245 consultative mail readability predicate (`unreadable_reason`) joins
the `python:mail` row: its equality with the core reasons on the body as
`submit` normalizes it (edge whitespace trimmed, Cc whitespace included), its
`MAX_BODY_BYTES` bound, its no-body-in-the-reason rule, its non-string refusal
and the unchanged `submit` refusals are all witnessed there.
The #10251 public pricing (`ameesh.public.cost.price`) has its own
`python:cost` row: the frozen signature and record, the equality with
`CostBook.turn_usage` on Claude, Codex, resident and DeepSeek streams
(complete, interrupted, sub-agent, cache, prompt tier, off-peak, unknown
model), and the absence of any file or database read.
The #10250 bench accounting (`ameesh.public.accounting.reserve`/`settle`) has
its own `python:accounting` row: the frozen signatures and constants, the
refusal of any target but a fixture, of any attached database whatever its
name (never written) and of an invalid request before a write,
the reserve → settle and reserve → release round trips, the envelope, replay,
foreign-owner, unknown-agent, unknown-account and busy-agent refusals, two
concurrent reservations, and the runner's admission left unchanged.
The #10248 billing-account envelope (`Fixture.account_budget`, constant
`ACCOUNT_BUDGET_SCHEMA`) joins the same two rows: the frozen signature and
constant and the refusals of a bad account, a zero, negative, non-finite or
non-numeric amount and an unknown zone before any write join `python:fixture`;
the report's amount, zone, period, reset and zero amounts, the read through
`ameesh budget account --json`, the absence of a reservation row in
`ameesh reservations --json`, the replacement of the envelope and its
idempotence join `fixture`, with the external witness's `account_budget` check.
The #11795 fragment adds `ameesh capabilities` and the optional canon
`extensions.ameesh.requires_ameesh`; the document shape, the no-database CLI,
the PEP 440 parsing, the canon validation and the refusal before attribution
are witnessed in `tests.test_11795_requires_capabilities`.
