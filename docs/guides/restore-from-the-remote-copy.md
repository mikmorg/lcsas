# Restore from the remote copy

If your backup job copies the mirror to an S3 bucket
([how](your-own-backup-job.md#a-remote-copy-of-the-mirror)), your family can
restore from that copy too, with the META disc and a printed card. This page
is how to prepare that, once, and how to try it.

The discs come first. They need no internet, no account and no bill. The
remote copy is for the day when discs are lost, or some cannot be read.

- [What it needs](#what-it-needs)
- [Make a key that can only read](#make-a-key-that-can-only-read)
- [Fill in the card](#fill-in-the-card)
- [Try it](#try-it)
- [When only some discs are missing](#when-only-some-discs-are-missing)
- [What it costs](#what-it-costs)
- [What has been tested](#what-has-been-tested)

The program is **restic**, which every META disc has for Windows, macOS and
Linux. The restore scripts on that disc do not know about the remote copy:
whoever restores types the lines of the card.

## What it needs

- **A copy made file by file**, so that the folder in the bucket holds
  `config`, `data`, `index`, `keys` and `snapshots` as the mirror does.
- **A storage class that opens at once**: in Amazon S3 that is Standard,
  Standard-IA, One Zone-IA or Glacier Instant Retrieval. From Glacier Flexible
  Retrieval and Deep Archive, each file must first be asked for and waited
  for, up to two days. The card does not work with those. The same goes for
  the two archive access tiers of Intelligent-Tiering, which are off unless
  you turn them on.
- **An account that stays open.** When you close an Amazon account you have 90
  days to open it again; after that, Amazon deletes what is in it. An account
  that is no longer paid goes the same way. Put the account, and the card or
  bank account that pays for it, among the papers your family will find
  ([ESTATE_PLANNING.md](../ESTATE_PLANNING.md)).

## Make a key that can only read

Do not put the key of your backup job on a card: it can write. Make one that
can read this bucket and nothing else. In the Amazon console, under **IAM**:

1. **Users**, **Create user**. Give it a name such as `restore-only`, and no
   access to the console.
2. Open the user: **Add permissions**, **Create inline policy**, **JSON**.
   Paste this, with your bucket's name in both places:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": "s3:ListBucket",
        "Resource": "arn:aws:s3:::MY-BUCKET"},
       {"Effect": "Allow", "Action": "s3:GetObject",
        "Resource": "arn:aws:s3:::MY-BUCKET/*"}
     ]
   }
   ```

3. **Security credentials**, **Create access key**. Keep the page open: it
   shows the secret key only once.

If the bucket is encrypted with a KMS key of your own, the user also needs
`kms:Decrypt` for that key.

Whoever finds this key can download the encrypted files, and you pay for the
download. They cannot read them without the password, and they cannot change
or delete anything. If a card is lost, delete its key in the console, make
another and print the cards again.

## Fill in the card

Copy [REMOTE_COPY_CARD.txt](../REMOTE_COPY_CARD.txt) for each backup set, open
the copy in an editor, and use *Replace all* for each of these:

| Word | Put there |
|---|---|
| `MY-NAME`, `MY-DATE` | your name, today's date |
| `MY-SET` | the backup set, by the name on your other cards |
| `MY-SIZE` | its size in GB, and some more for the years to come |
| `MY-KEY-ID`, `MY-SECRET` | the key that can only read |
| `MY-REGION` | where the bucket is, for example `us-east-1` |
| `MY-BUCKET` | the bucket's name |
| `MY-FOLDER` | the folder in the bucket that holds `config` and `data` |

With a service other than Amazon, put its address in place of
`s3.MY-REGION.amazonaws.com`. Is the password split? Then write on the card
that the share cards must be joined first, as the estate card says ("by
hand").

Print it in a font where `0` and `O`, and `1`, `l` and `I`, look different.
**Then delete the filled-in file.**

- Keep the card like a set of discs: **never where the password is**. The two
  together open everything, from anywhere.
- Keep one copy away from the discs. It is for the day they are gone.
- Write on the [estate card](../ESTATE_PLANNING.md) that there is a remote
  copy card, and where.

## Try it

Do this once before you rely on it, and again each year: on a computer that
never had your keys, with the card and nothing else. Step 3's first line
already shows that the key, the address and the password are right. For a small
test, put `--include` and one folder at the end of the last line:

```
./restic restore latest --no-lock --target ~/restored --include /home/jane/Letters
```

`--no-lock` must stay on every line: without it restic tries to write a lock
file, which this key may not.

See also that the key cannot write. Without `--no-lock`, this must end with
"unable to create lock" and "Access Denied":

```
./restic snapshots
```

If it lists the backups, the key can write: make another.

## When only some discs are missing

Restore from the discs first, as always. When the restore asks for a disc you
do not have, skip it; at the end, `RESTORE_FAILURES.txt` lists the files that
are not complete. Then follow the remote copy card, with the folder of the
first restore at the end of the last line. restic reads what is there, keeps
what is right, and downloads only the packs it needs for the rest.

`RESTORE_FAILURES.txt` stays where it is. Delete it when restic has ended
without an error.

On Windows, restic cannot make files with any of `: ? * " < > |` in the name.
It names each one and goes on. Use a Mac or Linux for those.

## What it costs

Amazon takes money for data that leaves it: about 9 US cents for each GB after
the first 100 GB of a month, in January 2027. The cheaper storage classes add
a fee for each GB read. A full restore of 1 TB is then about 80 dollars or
more, on the bill of the account.

## What has been tested

`tests/recovery_hardening/test_remote_copy_card.py` runs the card's own lines
for Linux, with the restic that the META disc has, against a stand-in for an S3
server that refuses every write: a full restore, one that stopped, and one
after a restore with a pack missing. The lines for Windows were run by hand
under Wine. Not tested: a real Amazon bucket with a real key, and a Mac. So do
[try it](#try-it) with yours.
