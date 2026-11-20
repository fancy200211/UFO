from ufo.prompter.basic import BasicPrompter


class SentryPrompter:
    def __init__(self, prompt_path: str):
        self.templates = BasicPrompter.load_prompt_template(prompt_path)

    def hard_guidance(self, failure, required_format: str) -> str:
        return self.templates["hard_guidance"].format(
            **failure.model_dump(), required_format=required_format
        )
