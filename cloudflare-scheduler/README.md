# Moksh Mode daily schedule fallback (Cloudflare Worker)

GitHub Actions ka apna cron primary trigger hai (02:00 IST = 20:30 UTC).
Ye Worker GitHub par har 5 minute check karta hai 20:35–22:55 UTC ke beech
(02:05–04:25 IST). Agar aaj ke 20:30 UTC ke baad ka `Daily Video` run missing
ya failed hai, to workflow ko dispatch karta hai. Din me max 3 failed attempts
ke baad retry band kar deta hai.

Workflow ka concurrency group aur workflow me daily one-upload guard duplicate
real upload rokte hain, agar GitHub ka cron late start ho ya Worker aur cron
dono trigger ho jayein.

## Cost aur permissions

Worker ek Cron Trigger use karta hai aur din me kuch hi GitHub API calls, isliye
Cloudflare Workers Free limits ke andar aata hai. GitHub Actions usage same
rehta hai.

GitHub fine-grained PAT chahiye:
- Repository access: sirf `kartik-pareek-ai/video-to-anime`
- Permissions: **Actions: Read and write** (workflow dispatch aur run reads)

Token sirf Cloudflare secret `GITHUB_TOKEN` me rahega. Token ko chat me paste
mat karna, repo me commit mat karna.

## Deploy

1. Is directory me `npx wrangler login` chalao (Kartik ka Cloudflare account).
2. `npx wrangler deploy`
3. `npx wrangler secret put GITHUB_TOKEN` (hidden prompt me PAT paste karo)
4. Cron confirm karo: `npx wrangler triggers list`
   (`*/5 20-22 * * *` UTC hona chahiye)
5. **Workers & Pages → moksh-daily-dispatch → Logs** me dispatch errors dekho.

## Local tests

```bash
node --test cloudflare-scheduler/test/worker.test.mjs
```

Ye Worker deploy nahi karta. Pehle video approve hone ke baad workflow enable
karna hai; tab tak `VTA_APPROVED=false` rehne se dispatch runs dry-run hote hain.
