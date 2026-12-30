"""tests/test_resources.py - What a job touched, and where it ran."""
import unittest

from tally.cli import located
from tally.github import location_of
from tally.resources import summed, touched


class Resources(unittest.TestCase):
    def test_a_server_started_and_ended_is_one_line(self):
        started = touched("aws ec2 run-instances --region eu-west-1 --instance-type t4g.nano", '{"InstanceId": "i-0123456789abcdef0"}')
        ended = touched("aws --region eu-west-1 ec2 terminate-instances --instance-ids i-0123456789abcdef0")
        self.assertEqual(summed(started + ended), ["AWS server t4g.nano i-0123456789abcdef0, eu-west-1: started and ended"])

    def test_a_region_set_on_an_earlier_line_and_an_unprinted_id(self):
        command = ('export AWS_PROFILE=p AWS_REGION=eu-west-1 AWS_PAGER=""\n'
                   "ID=$(aws ec2 run-instances --instance-type t4g.nano --query x --output text)\n"
                   'aws ec2 terminate-instances --instance-ids "$ID"')
        self.assertEqual(summed(touched(command)), ["AWS server t4g.nano, eu-west-1: started and ended"])

    def test_reads_dry_runs_and_failures_leave_nothing(self):
        for command in ("aws ec2 describe-instances", "aws s3 cp s3://b/k .", "aws ec2 run-instances --dry-run",
                        "aws logs start-query --log-group-name x", "echo aws ec2 run-instances"):
            self.assertEqual(touched(command), [], command)
        self.assertEqual(touched("aws lambda delete-function --function-name f", failed=True), [])

    def test_names_are_kept_and_values_are_not(self):
        got = summed(touched("aws ssm put-parameter --name /a/b --value hunter2 && aws s3 sync dist s3://site-dev/x"))
        self.assertEqual(got, ["AWS ssm /a/b: put-parameter", "S3 bucket site-dev: updated"])

    def test_terraform_and_git_say_what_they_did(self):
        self.assertEqual(summed(touched("terraform apply", "aws_sns_topic.a: Creation complete after 1s [id=x]", failed=True)),
                         ["Terraform aws_sns_topic.a: created"])
        self.assertEqual(summed(touched("git push origin main", "To https://github.com/o/r.git\n   1234567..89abcde  main -> main\n")),
                         ["GitHub o/r main: pushed"])


class Location(unittest.TestCase):
    def test_runner_labels(self):
        self.assertEqual(location_of([{"labels": ["ubuntu-latest"]}, {"labels": ["self-hosted", "my-mac"]}]), "GitHub runner, Mac runner")
        self.assertEqual(location_of([{}]), "")

    def test_old_rows_get_only_what_they_prove(self):
        rows = [{"id": "a", "kind": "cloud thread"}, {"id": "gh:1", "kind": "CI run", "by": "GitHub Actions"}, {"id": "s", "kind": "step", "by": "Command"}]
        self.assertEqual([(r["id"], r["location"]) for r in located(rows)], [("a", "Cloud")])
