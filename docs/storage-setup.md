# Storage for publishing (S3 / Cloudflare R2)

Instagram's API doesn't take uploads: when you publish, Meta **downloads** each image and
video from a public web address. The portal stays on your home network, so at posting time
it:

1. uploads the file to your bucket under a long random name,
2. gives Instagram a **signed link that expires** (after an hour by default),
3. deletes the file as soon as the post is published (or has failed).

The bucket itself stays private. Any S3-compatible service works; Cloudflare R2 is the
simplest and this use stays well inside its free tier (no download fees, files exist for
minutes).

## Cloudflare R2

1. Log in at <https://dash.cloudflare.com> (a free account is fine) and open **R2 Object
   Storage**. Cloudflare asks for a payment method before it enables R2.
2. **Create bucket**, e.g. `ig-temp`. Location: Automatic. Leave public access **off**.
3. Safety net: in the bucket's **Settings > Object lifecycle rules**, add a rule for the
   prefix `social-portal-tmp/` that deletes objects **after 1 day**, in case a cleanup is
   ever interrupted.
4. Back in R2, **Manage API tokens > Create API token**: permission **Object Read & Write**,
   limited to the `ig-temp` bucket. Copy the **Access Key ID**, the **Secret Access Key** and
   the **S3 endpoint** (`https://<account-id>.r2.cloudflarestorage.com`). The secret is only
   shown once.
5. Portal > **Settings > Storage**:

   | Field | Value |
   |---|---|
   | Endpoint | `https://<account-id>.r2.cloudflarestorage.com` |
   | Bucket | `ig-temp` |
   | Region | `auto` |
   | Access key ID / Secret access key | from step 4 |
   | Folder in the bucket | `social-portal-tmp/` (match the lifecycle rule) |
   | Public address | leave empty |

6. **Save and test**. The test uploads a small file, downloads it through a signed link the
   way Meta would, and deletes it.

## Other services

- **AWS S3:** leave Endpoint empty. Region can stay empty: the portal looks it up (or type it,
  e.g. `us-east-1`; the S3 bucket list shows it). The IAM user needs this policy - in the AWS
  console: **IAM > Users > (your user) > Permissions > Add permissions > Create inline policy >
  JSON**, paste it with your bucket name, then **Next** and **Create policy**:

  ```json
  {
    "Version": "2012-10-17",
    "Statement": [{
      "Sid": "SocialPortalTemporaryFiles",
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::YOUR-BUCKET/social-portal-tmp/*"
    }]
  }
  ```

  Keep "Block all public access" on - signed links still work. Add the safety net under the
  bucket's **Management > Create lifecycle rule**: prefix `social-portal-tmp/`, expire current
  versions after 1 day.
- **Backblaze B2:** Endpoint `https://s3.<region>.backblazeb2.com` (shown on the bucket),
  an application key limited to the bucket, Region as in the endpoint.
- **Public bucket instead of signed links:** only if you already serve a bucket publicly
  (e.g. an R2 custom domain): put its address in "Public address". Signed links are the
  default because they keep the bucket private.

## Why not serve the files from home?

You could expose the portal through a tunnel instead, but then a piece of your home network
is reachable from the internet all the time. With the bucket, nothing connects in, and the
only public copies of your media exist for the few minutes Instagram needs them.
