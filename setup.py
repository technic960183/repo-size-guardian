"""
Setup configuration for repo-size-guardian.
"""

from setuptools import find_packages, setup

with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read()

setup(
    name="repo-size-guardian",
    version="1.0.0",
    author="Yuan-Ming Hsu",
    url="https://github.com/technic960183/repo-size-guardian",
    license="MIT",
    description=(
        "Blocks large or disallowed files from entering your repo's Git "
        "history via PRs, not just the final diff."
    ),
    long_description=long_description,
    long_description_content_type="text/markdown",
    packages=find_packages(),
    python_requires=">=3.8",
    install_requires=["PyYAML>=5.1", "pathspec>=0.10.2"],
    entry_points={
        "console_scripts": [
            "repo-size-guardian=repo_size_guardian.main:main",
        ],
    },
    classifiers=[
        "Development Status :: 5 - Production/Stable",
        "Intended Audience :: Developers",
        "Operating System :: OS Independent",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.8",
        "Programming Language :: Python :: 3.9",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
    ],
)
