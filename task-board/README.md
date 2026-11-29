# Task Board

A very small story board for two people:

- **Create stories from notes.** Paste rough notes; Claude (on Amazon Bedrock) proposes user stories; tick the ones you want and they land in **To Do**.
- **Board.** Four columns: To Do, In Progress, Blocked, Done. Drag cards between columns. Click a card to see or edit its details.
- **Summary.** Counts per status, what's blocked, what's in progress, what finished in the last 14 days, open work per person.
- **Agenda.** Pick the next meeting date; Claude writes an agenda from what changed since the last meeting. Agendas are saved and can be copied as text.

## How it is built

```
Browser ──HTTPS──> Lambda function URL ──> one Lambda function (Python)
                                              ├── DynamoDB table (tickets + agendas)
                                              └── Claude on Amazon Bedrock (stories + agendas)
```

One Lambda function serves the web page and the API, so there is no S3, CloudFront or API Gateway to set up or pay for. A shared password protects the board.

| File | What it is |
|---|---|
| `template.yaml` | AWS SAM template: the table, the function, its permissions and its public URL |
| `src/app.py` | The Lambda function: page, API routes, DynamoDB access, Bedrock calls |
| `src/static/index.html` | The whole web app: board, ticket details, summary, agenda |
| `src/requirements.txt` | Python dependency: the Anthropic SDK with Bedrock support |

## Cost

For two people and about 30 AI calls a month: **about $0.05 to $1 a month.** Lambda, DynamoDB and logs stay inside AWS's free limits at this usage; the AI calls cost cents. Check Bedrock's current Claude prices on the AWS pricing page.

---

## Launch, step by step

You need about 30 minutes the first time.

### 1. Install the tools (on your computer)

1. **AWS CLI v2:** https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html
2. **AWS SAM CLI:** https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html
3. **Python 3.13**, or **Docker** if you'd rather not install Python 3.13 (see step 5).

Check they work:

```bash
aws --version
sam --version
python3 --version
```

### 2. Sign in to AWS from the command line

Create an IAM user (or use AWS IAM Identity Center) with permission to deploy: for a personal account, the `AdministratorAccess` policy is the simple option. Then:

```bash
aws configure
# AWS Access Key ID:     <your key>
# AWS Secret Access Key: <your secret>
# Default region name:   ap-south-1      <- or the region you want, e.g. us-east-1
# Default output format: json
```

Pick a region where Claude is offered on Bedrock. Mumbai (`ap-south-1`), Hyderabad (`ap-south-2`), Singapore (`ap-southeast-1`), N. Virginia (`us-east-1`) and others all are.

### 3. Turn on Claude in Amazon Bedrock

1. Open the AWS console, switch to the region you chose, and go to **Amazon Bedrock**.
2. Open **Model access** (or **Model catalog**) and request access to **Claude Opus 5.5** by Anthropic. If AWS asks for a use-case form, fill it in.
3. Wait until it shows **Access granted** (usually a few minutes).

If Opus 5.5 isn't available to your account, request **Claude Sonnet 5.5** or **Claude Haiku 5.5** instead and use its ID in step 6.

### 4. Get the code

Put the `task-board` folder anywhere on your computer and open a terminal in it:

```bash
cd task-board
```

### 5. Build

```bash
sam build
```

If you don't have Python 3.13 installed, build inside Docker instead:

```bash
sam build --use-container
```

### 6. Deploy

```bash
sam deploy --guided
```

Answer the questions like this:

| Question | Answer |
|---|---|
| Stack Name | `task-board` |
| AWS Region | the region from step 2 |
| Parameter AppPassword | a strong shared password (8+ characters). Both of you will type it to open the board |
| Parameter ModelId | press Enter for `anthropic.claude-opus-5-5`, or type `anthropic.claude-sonnet-5-5` / `anthropic.claude-haiku-5-5` |
| Confirm changes before deploy | `y` |
| Allow SAM CLI IAM role creation | `y` |
| Disable rollback | `n` |
| BoardFunction Function Url has no authentication. Is this okay? | `y` (the app checks the password itself) |
| Save arguments to configuration file | `y` |
| SAM configuration file / environment | press Enter for the defaults |

When it asks **Deploy this changeset?**, type `y`. It finishes in two or three minutes and prints:

```
Key     BoardUrl
Value   https://abc123xyz.lambda-url.ap-south-1.on.aws/
```

### 7. Open the board

Open the **BoardUrl** in your browser, type the password, and you're in. Share the URL and the password with your teammate. The URL works on phones too. Dragging cards needs a mouse; on a phone, tap a card and change its **Status**.

### 8. Set a spending alert (recommended)

In the AWS console go to **Billing and Cost Management → Budgets → Create budget**, choose **Zero spend budget** or a **Monthly cost budget** of $1–5, and add your email. You'll get an email if anything starts costing money.

---

## Everyday tasks

**Update after changing the code**

```bash
sam build && sam deploy
```

**Change the password or the model.** Run `sam deploy --guided` again and give new answers.

**See errors.** If the app says "Something went wrong", read the function's logs:

```bash
sam logs --stack-name task-board --name BoardFunction --tail
```

**Remove everything**

```bash
sam delete --stack-name task-board
```

The DynamoDB table is kept on purpose so you can't lose your tickets by accident. Delete it in the DynamoDB console if you no longer need it.

## Troubleshooting

| Message | Fix |
|---|---|
| "Bedrock refused access. Check model access..." | Step 3: model access isn't granted yet in this region, or you chose a model your account can't use |
| "Model ... is not available in region ..." | Pick a model offered in your region, or redeploy in another region |
| "Bedrock is busy" | Wait a minute and try again |
| "Wrong password" | Use the password set in step 6, or set a new one with `sam deploy --guided` |
| `sam build` fails on Python version | Use `sam build --use-container` (needs Docker running) |

## Security notes

- The board is reachable by anyone who has both the URL and the password. Use a long password and share it only with your teammate.
- The password is stored in the Lambda function's settings: anyone with access to your AWS console can read it.
- Traffic is HTTPS. Data stays in your own AWS account: DynamoDB for tickets, and Bedrock for the AI calls.
- If the model declines a request, the app shows a message and nothing is saved. There's no automatic fallback to another model.

## Changing the AI behaviour

The instructions Claude follows are in `src/app.py`: `STORY_SYSTEM` for stories and `AGENDA_SYSTEM` for agendas. Edit the text, then run `sam build && sam deploy`.
