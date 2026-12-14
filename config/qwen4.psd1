@{
    # One selector; inference settings below stay shared by both runtimes.
    ActiveBackend = "upstream"
    LMStudioBackendDirectory = "%USERPROFILE%\.lmstudio\extensions\backends\llama.cpp-win-x86_64-nvidia-cuda-avx2-2.86.1"
    LMStudioCudaVendorDirectory = "%USERPROFILE%\.lmstudio\extensions\backends\vendor\win-llama-cuda-vendor-v2"
    LMStudioMinimumLlamaCppBuild = 12971
    LMStudioExpectedCommit = "59b7165"
    UpstreamBackendDirectory = "backends\upstream\b13145-efa8709"
    UpstreamCudaVendorDirectory = "backends\upstream\b13145-efa8709\cudart"
    UpstreamMinimumLlamaCppBuild = 13145
    UpstreamExpectedCommit = "efa8709c5421c9c9303aeab8e3a30efa5534c118"

    # Actual location confirmed by the user.
    ModelDirectory = "%USERPROFILE%\.lmstudio\models\SC117\Qwen4-35B-A3B-abliterated-UD-GGUF"
    Shard1 = "Qwen4-35B-A3B-abliterated-UD-IQ4_XS-00001-of-00002.gguf"
    Shard2 = "Qwen4-35B-A3B-abliterated-UD-IQ4_XS-00002-of-00002.gguf"
    UpstreamLora = "%USERPROFILE%\.lmstudio\models\SC117\Qwen4-35B-A3B-abliterated-UD-GGUF\qwen4-35b-a3b-multilingual-fix.gguf"

    # Optional. Leave empty for text-only OpenCode coding.
    VisionProjector = "%USERPROFILE%\.lmstudio\models\SC117\Qwen4-35B-A3B-abliterated-UD-GGUF\mmproj-BF16.gguf"

    ModelAlias = "qwen4-abliterated-ud-iq4-xs"
    Host = "127.0.0.1"
    Port = 18082

    # Owner/architect accepted this profile for personal pilot on 2026-12-11:
    # Q8/Q8, Batch 1024, UBatch 1024, Threads 6, Context 131072.
    # Status: PERSONAL_PILOT_ACCEPTED; not final production acceptance.
    ContextSize = 131072
    BatchSize = 1024
    UBatchSize = 1024
    Threads = 6
    Parallel = 1

    CacheTypeK = "q8_0"
    CacheTypeV = "q8_0"

    # Qwen4 PLE: host-side table, lazy row reads from mmap-backed GGUF.
    LoadMode = "mmap"
    LazyMode = "on"

    # Leave GPU layer count unset so --fit can select a device-memory-safe split.
    # Do not set -ot here: this backend aborts auto-fit when a manual tensor override is present.
    # The model's lazy PLE tensor is already mapped to host memory by its GGUF metadata.
    FitMode = "on"
    GpuLayers = ""

    # Verbose is temporarily enabled to capture actual layer/buffer placement.
    # Turn off after collecting the first diagnostic log if desired.
    VerboseLogging = $true

    UseApiKey = $true
    ApiKeyFile = "data/secrets/api-key.txt"
    ApiKeyEnvironmentVariable = "QWEN4_DIRECT_API_KEY"

    # MTP remains opt-in; do not enable for baseline validation.
    MtpDraftNMax = 2

    StartupTimeoutSeconds = 600
}
