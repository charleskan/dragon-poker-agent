#!/usr/bin/env bash
gcloud iam workload-identity-pools providers update-oidc github \
  --project=drapo-prod-12345 \
  --location=global \
  --workload-identity-pool=drapo-actions \
  --attribute-condition="assertion.repository_id=='1497098712' && assertion.repository_owner_id=='71898304' && assertion.actor_id=='71898304' && assertion.ref=='refs/heads/main' && assertion.event_name in ['push','workflow_dispatch'] && assertion.workflow_ref=='charleskan/dragon-poker-agent/.github/workflows/drapo-apply.yml@refs/heads/main'" \
  --attribute-mapping="google.subject=assertion.sub,attribute.stage=assertion.sub.endsWith(':environment:drapo-publish')?'publish':(assertion.sub.endsWith(':environment:drapo-apply')?'apply':'plan')"
