output "ingest_url" { value = "${aws_apigatewayv2_api.this.api_endpoint}/ingest" }
output "read_url" { value = var.public ? "${aws_apigatewayv2_api.this.api_endpoint}/traces" : "not public: the route answers 404" }
output "trail_bucket" { value = aws_s3_bucket.trail.bucket }
output "detector_id" { value = aws_guardduty_detector.this.id }
