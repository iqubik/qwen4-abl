@{
    # LM Studio's installed CUDA backend. Keep the existing backend unchanged.
    BackendDirectory = "%USERPROFILE%\.lmstudio\extensions\backends\llama.cpp-win-x86_64-nvidia-cuda-avx2-2.86.1"
    CudaVendorDirectory = "%USERPROFILE%\.lmstudio\extensions\backends\vendor\win-llama-cuda-vendor-v2"

    # Actual location confirmed by the user.
    ModelDirectory = "%USERPROFILE%\.lmstudio\models\SC117\Qwen4-35B-A3B-abliterated-UD-GGUF"
    Shard1 = "Qwen4-35B-A3B-abliterated-UD-IQ4_XS-00001-of-00002.gguf"
    Shard2 = "Qwen4-35B-A3B-abliterated-UD-IQ4_XS-00002-of-00002.gguf"

    # Optional. Leave empty for text-only OpenCode coding.
    VisionProjector = ""

    ModelAlias = "qwen4-abliterated-ud-iq4-xs"
    Host = "127.0.0.1"
    Port = 18082

    # Operator-selected working profile after final-128k screening:
    # Q8/Q8, Batch 512, UBatch 256, Threads 6, Context 131072.
    # Candidate passed its own quality and long-tools cases; automated pair gate
    # remained KEEP_REFERENCE because the reference control failed its final JSON gate.
    # This is an explicit operator choice, not an automated production-approval claim.
    ContextSize = 131072
    BatchSize = 512
    UBatchSize = 256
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
    MtpDraftNMax = 1

    StartupTimeoutSeconds = 600
    MinimumLlamaCppBuild = 12971
}
