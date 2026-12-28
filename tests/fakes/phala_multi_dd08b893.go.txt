//go:build cloud_gcp && llm_multi && !cloud_aws && !cloud_azure

package trustedrouter

func init() {
	confidentialEmbeddingRoutes[[3]string{"phala", "qwen/qwen3-embedding-8b-phala", "qwen/qwen3-embedding-8b"}] = false
}
