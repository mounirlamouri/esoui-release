# esoui-release

Publishes updates of my Elder Scrolls Online addons to
[ESOUI](https://www.esoui.com) from their GitHub releases.

The ESOUI token can update every addon on the account, so it's kept here and
nowhere else. Everything about an addon stays in the addon's own repo.

## Release an update

First, in the addon's repo: bump the version, add its change log entry, push a
version tag and publish a GitHub release with the zip attached.

Then run **Actions > Release to ESOUI > Run workflow**, or:

```sh
gh workflow run release.yml -R mounirlamouri/esoui-release -f addon=eso-antiquity-curator -f tag=v1.1.0 -f mode=publish
```

1. **Collect and check** reads the texts and the zip at that tag, and checks
   them. It can't see the token. Its summary shows what would be sent.
2. **Send to ESOUI** waits for my approval. It then checks that the ID belongs
   to the right addon, sends the update to ESOUI's test address, and only then
   publishes it.

`mode=test`, the default, stops after the test address and publishes nothing.

Texts can hold any character. They are sent the way ESOUI's own form sends
them: windows-1252, with HTML codes such as `&#8594;` for everything else.

An addon's first upload still has to be made on ESOUI's website.

## Connect an addon

1. Add an `esoui.json` at the root of the addon's repo:

   ```json
   {
     "id": 5286,
     "title": "Antiquity Curator",
     "zip": "AntiquityCurator-{version}.zip",
     "description": "docs/esoui-description.txt",
     "changelog": "docs/esoui-changelog-{version}.txt"
   }
   ```

   | Field | Meaning |
   |---|---|
   | `id` | The number in the addon's ESOUI address |
   | `title` | Its name on ESOUI. The release stops if they differ |
   | `zip` | The file attached to the GitHub release |
   | `description` | The page text, in BBCode |
   | `changelog` | One file per version, joined newest first. Without `{version}`, one file with the full log |

2. Add the repo's name to the `addon` list in
   [release.yml](.github/workflows/release.yml).
3. Run it in test mode. A release made before `esoui.json` existed works too,
   in test mode only.

## The token

It's the `ESOUI_API_TOKEN` secret of the `esoui` environment, created on
[ESOUI's token page](https://www.esoui.com/downloads/filecpl.php?action=apitokens).
If it leaks, delete it there first, then create a new one and replace the secret.

## Tests

```sh
python3 -m unittest discover -s tests
```
