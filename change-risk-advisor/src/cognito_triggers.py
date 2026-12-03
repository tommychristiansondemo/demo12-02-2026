"""Cognito triggers: demo self-registration with a chosen role (user/admin)."""
import boto3

ROLES = {"user", "admin"}
idp = boto3.client("cognito-idp")


def pre_signup(event, context):
    role = event["request"].get("userAttributes", {}).get("custom:role", "user")
    if role not in ROLES:
        raise Exception("role must be 'user' or 'admin'")
    event["response"]["autoConfirmUser"] = True  # demo: no email / verification
    return event


def post_confirmation(event, context):
    if event.get("triggerSource") == "PostConfirmation_ConfirmSignUp":
        role = event["request"]["userAttributes"].get("custom:role", "user")
        idp.admin_add_user_to_group(UserPoolId=event["userPoolId"], Username=event["userName"],
                                    GroupName=role if role in ROLES else "user")
    return event
