export type ApiProtocol = 'openai_compatible' | 'gemini_native' | 'seedream_native';
export interface ImageProtocolCapabilities { source: string; param_keys: string[]; max_input_images: number; stream: boolean; known_models?: string[]; output_formats?: string[]; aspect_ratios?: string[]; resolutions?: string[]; sizes?: string[] }
export type ViewMode = 'explore' | 'cards' | 'gallery' | 'agent';
export type AppearancePreset = 'pure_white' | 'gallery_vermilion' | 'pine_archive' | 'aubergine_ink';
export type UploadImageRole = 'result_image' | 'reference_image';
export type UiLanguage = 'zh_hant' | 'zh_hans' | 'en';
export type AiProvider = TitleSuggestionProvider | 'openai_compatible';
export type ApiNetworkMode = 'direct' | 'environment' | 'proxy';
export interface ApiNetworkConfig { network_mode?: ApiNetworkMode; proxy_url_present?: boolean; proxy_endpoint?: string }
export interface ApiNetworkUpdate { network_mode: ApiNetworkMode; proxy_url?: string; remove_proxy_url?: boolean }
export type ApiServicePreset = 'generic' | 'muse';
export interface ApiConnectionConfig extends ApiNetworkConfig { protocol?: ApiProtocol; service_preset?: ApiServicePreset; service_preset_mode?: 'auto' | 'manual'; image_capabilities?: ImageProtocolCapabilities; display_name: string; base_url: string; model: string; timeout: number; api_key_present: boolean; models?: string[]; base_url_mode?: 'versioned' | 'custom'; stream?: boolean; partial_images?: number; response_format?: 'auto' | 'b64_json' | 'url' }
export type ApiConnectionSave = Omit<ApiConnectionConfig, 'api_key_present' | 'proxy_url_present' | 'proxy_endpoint'> & Partial<ApiNetworkUpdate> & { api_key?: string; make_default?: boolean };
export interface CatalogModel { owned_by?: 'muse'; id: string; image_generation: boolean | null; text_generation?: boolean | null; capability_source?: 'api' | 'documentation' | 'unknown' }
export interface ModelCatalog { models: CatalogModel[]; fetched_at: string | null; checked_at: string | null; error: string | null }
export interface ApiConnectionProfile extends ApiConnectionConfig { id: string; configured: boolean; model_catalog?: ModelCatalog }
export interface ApiConnectionProfiles { profiles: ApiConnectionProfile[]; default_profile_id: string | null }
/** Legacy names remain aliases for old callers; storage and frozen IDs do not change. */
export type OpenAICompatibleConfig = ApiConnectionConfig;
export type OpenAICompatibleProfileSave = ApiConnectionSave;
export type OpenAICompatibleProfile = ApiConnectionProfile;
export type OpenAICompatibleProfiles = ApiConnectionProfiles;
export interface ConnectionDiscoveryDraft extends Partial<ApiNetworkUpdate> { service_preset?: ApiServicePreset; service_preset_mode?: 'auto' | 'manual'; profile_id?: string; protocol: ApiProtocol; base_url: string; base_url_mode: 'versioned' | 'custom'; api_key?: string }
export interface ConnectionModelDiscovery extends ModelCatalog { detected_service_preset?: 'muse'; source: 'remote' | 'reference'; connection_checked: boolean; generation_checked: false; error_code: string | null }
export type TitleSuggestionProvider = 'openai_codex_oauth_native' | 'xai_grok_oauth';
export interface PromptRecord { id: string; item_id: string; language: string; text: string; is_primary: boolean; is_original?: boolean; provenance?: Record<string, unknown> }
export interface ImageRecord { id: string; item_id: string; original_path: string; thumb_path?: string; preview_path?: string; width?: number; height?: number; generation_provider?: string | null; generation_model?: string | null; role?: UploadImageRole; sort_order?: number }
export interface ItemImageUpdate { id: string; role: UploadImageRole }
export interface ItemImageEdit {
  images: ItemImageUpdate[];
  expected_images: ItemImageUpdate[];
  removed_ids: string[];
  item_update: ItemUpdate;
}
export interface ClusterRecord { id: string; name: string; names?: Partial<Record<UiLanguage, string>>; description?: string; count: number; preview_images: string[]; preview_item_ids?: string[] }
export interface TagRecord { id: string; name: string; kind: string; count: number }
export interface AppConfig { version: string; library_path: string; database_path: string; preferred_prompt_language?: string; features?: { camelot?: { percival?: boolean } } }
export interface AppUpdateStatus { current_version: string; latest_version?: string | null; update_available: boolean; release_url?: string | null; update_command?: string | null; checked_at: string; error?: string | null; update_capability: 'in_app' | 'command_only' | 'source' | string; update_reason?: string | null; service_mode: string; active_generation_jobs: { running: number; queued: number }; can_restart: boolean; requires_manual_restart: boolean }
export interface AppUpdateRequest { target_version?: string | null; cancel_active_generation_jobs: boolean }
export interface AppUpdateResult { status: string; target_version: string; cancelled_generation_jobs: number; restart_mode: string; requires_manual_restart: boolean; message: string; stdout?: string; stderr?: string }
export interface CleanupFileRecord { path: string; bytes: number; reason: string }
export interface CleanupImageRecord { image_id: string; item_id: string; path?: string | null; reason: string }
export interface CleanupPreview { broken_image_records: CleanupImageRecord[]; unreferenced_files: CleanupFileRecord[]; total_bytes: number; preview_token: string }
export interface CleanupApplyRequest { preview_token: string; repair_missing_derivatives?: boolean; remove_broken_image_records: boolean; remove_unreferenced_files: boolean }
export interface CleanupApplyResult extends CleanupPreview { removed_broken_image_records: number; removed_unreferenced_files: number }
export interface GenerationProviderFeatures { text_to_image?: boolean; text_reference_to_image?: boolean; image_edit?: boolean; manual_result_upload?: boolean; title_suggestion?: boolean }
export interface GenerationProviderStatus { provider: string; display_name: string; auth_mode?: string; optional: boolean; configured: boolean; authenticated: boolean; available: boolean; state: string; status?: 'ready' | 'unavailable' | 'login_required' | 'auth_error'; message?: string | null; can_generate?: boolean; reason?: string | null; features: GenerationProviderFeatures; max_input_images?: number; token_present?: boolean; account_id?: string | null; auth_store_path?: string; image_models?: string[]; default_image_model?: string; model?: string; profiles?: OpenAICompatibleProfile[]; default_profile_id?: string | null }
export interface ProviderDeviceAuthStart { device_auth_id?: string; device_code?: string; user_code: string; verification_url: string; verification_uri?: string; verification_uri_complete?: string; expires_in?: number; interval?: number }
export type CodexNativeAuthStart = ProviderDeviceAuthStart
export interface CodexNativeAuthPending { provider: string; auth_mode?: string; status: 'pending' }
export type CodexNativeAuthPollResponse = GenerationProviderStatus | CodexNativeAuthPending
export interface CodexNativeAuthPollRequest { device_auth_id: string; user_code: string }
export interface GrokOAuthPollRequest { device_code: string }
export interface TitleSuggestionRequest { prompt_text: string }
export interface TitleSuggestionResponse { title: string; provider: TitleSuggestionProvider }
export interface GenerationJobCreate { source_item_id?: string; mode?: string; provider: string; model?: string | null; prompt_language?: string | null; prompt_text: string; edited_prompt_text?: string | null; reference_image_ids?: string[]; parameters?: Record<string, unknown> }
export type GenerationSetCount = 1 | 3 | 5 | 10
export interface GenerationJobSetCreate { job: GenerationJobCreate; count: GenerationSetCount }
export interface GenerationJobRecord extends GenerationJobCreate { id: string; status: string; generation_group_id?: string | null; generation_group_index?: number | null; generation_group_size?: number | null; result_path?: string | null; result_width?: number | null; result_height?: number | null; result_sha256?: string | null; metadata?: Record<string, unknown>; error?: string | null; accepted_image_id?: string | null; created_at: string; updated_at: string; started_at?: string | null; completed_at?: string | null; accepted_at?: string | null; discarded_at?: string | null; cancelled_at?: string | null }
export interface GenerationJobSetRecord { generation_group_id: string; provider: string; created_at: string; total: number; queued: number; running: number; succeeded: number; failed: number; accepted: number; discarded: number; cancelled: number; completed: number; remaining: number; jobs: GenerationJobRecord[] }
export interface GenerationProviderQueueState { provider: string; paused: boolean; paused_until?: string | null; retry_after_seconds: number; backoff_seconds: number }
export interface GenerationJobStatusCounts { queued: number; running: number; succeeded: number; failed: number; accepted: number; discarded: number; cancelled: number }
export interface GenerationJobList { jobs: GenerationJobRecord[]; total: number; limit: number; offset: number; status_counts?: GenerationJobStatusCounts; generation_sets?: GenerationJobSetRecord[]; provider_queue_states?: GenerationProviderQueueState[]; gallery_revision?: string; gallery_order?: string[]; gallery_next_id?: string | null }
export interface GenerationJobAcceptAsNewItemPayload { title?: string; auto_title?: boolean; cluster_name?: string; tags?: string[]; prompts?: Array<{language: string; text: string; is_primary?: boolean; is_original?: boolean; provenance?: Record<string, unknown>}>; model?: string; source_name?: string; source_url?: string; author?: string; notes?: string }
export interface GenerationJobAcceptResult { job: GenerationJobRecord; item: ItemDetail }
export interface GenerationJobRetryResult { discarded_job: GenerationJobRecord; retry_job: GenerationJobRecord }
export interface ItemSummary { id: string; title: string; demo_titles?: Partial<Record<UiLanguage, string>>; slug: string; model: string; source_name?: string; source_url?: string; cluster?: ClusterRecord; tags: TagRecord[]; prompts: PromptRecord[]; prompt_snippet?: string; first_image?: ImageRecord; rating: number; favorite: boolean; archived: boolean; deleted_at?: string | null; updated_at: string; created_at: string }
export interface ItemDetail extends ItemSummary { images: ImageRecord[]; notes?: string; author?: string }
export interface ItemList { items: ItemSummary[]; total: number; limit: number; offset: number }
export type ItemBatchAction = 'delete' | 'archive' | 'unarchive' | 'favorite' | 'unfavorite' | 'add_tags' | 'remove_tags' | 'move_collection'
export interface ItemBatchRequest { item_ids: string[]; action: ItemBatchAction; tags?: string[]; cluster_id?: string; cluster_name?: string }
export interface ItemBatchResult { requested: number; changed: number; skipped: number; failed: number; item_ids: string[]; errors: Record<string, string> }
export type ItemSortMode = 'updated_desc' | 'created_desc' | 'created_asc' | 'title_asc' | 'title_desc' | 'source_asc' | 'model_asc'
export interface ItemCreate { cluster_id?: string | null; title: string; cluster_name?: string; tags?: string[]; prompts: Array<{language: string; text: string; is_primary?: boolean; is_original?: boolean; provenance?: Record<string, unknown>}>; model?: string; source_name?: string; source_url?: string; author?: string | null; notes?: string }
export interface ItemUpdate extends Omit<Partial<ItemCreate>, 'source_url' | 'notes'> { source_url?: string | null; notes?: string | null }
