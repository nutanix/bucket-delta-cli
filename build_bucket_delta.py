#!/usr/bin/env python
# This is a build script to help build the bucket_delta python tool.
#
# Copyright (c) 2025 Nutanix Inc. All rights reserved.
# Author: hardik.ruparel@nutanix.com

import os
import sys
from subprocess import Popen, PIPE, CalledProcessError

class BuildTool(object):
  '''Class to build python binary using pyinstaller'''
  def __init__(self):
    '''Initialiser'''
    self.top = os.environ['TOP']
    self.spec_file = os.path.join(
      self.top, 'main/poseidon/tools/bucket_delta/bucket_delta.spec')
    self.build_path = os.path.join(
      self.top, 'main/poseidon/tools/bucket_delta/build')
    self.dist_path = os.path.join(
      self.top, 'build/poseidon/tools/bucket_delta')

  def execute(self, cmd, sh):
    '''Raw execution of command.'''
    cmd_list = cmd.split(' ')
    proc_out = None
    proc_err = None
    exit_code = None
    try:
        process = Popen(cmd_list, stdout=PIPE, stderr=PIPE, shell=sh)
        proc_out, proc_err = process.communicate()
        exit_code = int(process.returncode)
    except CalledProcessError as e:
        sys.stdout.write("Failed to build the tool bucket_delta")
        sys.exit(1)
    return {
        'cmd_output' : proc_out,
        'cmd_error'  : proc_err,
        'cmd_returncode' : exit_code
    }

  def build_binary(self):
    '''Cleanup and build binary.'''
    sys.stdout.write("Cleaning up existing build and dist directories\n")
    if os.path.exists(self.build_path):
      # remove the build directory if it already exists
      cmd_rm = "rm -rf {}".format(self.build_path)
      self.execute(cmd_rm, sh=False)

    if os.path.exists(self.dist_path):
      # remove the dist directory if it already exists
      cmd_rm = "rm -rf {}".format(self.dist_path)
      sys.stdout.write(cmd_rm)
      self.execute(cmd_rm, sh=False)

    try:
      sys.stdout.write("Building package bucket_delta\n")
      cmd_pyinstaller = "pyinstaller --distpath {} -F {}".format(
        self.dist_path, self.spec_file)
      cmd_op =  self.execute(cmd_pyinstaller, sh=False)
      if cmd_op['cmd_returncode'] != 0:
          sys.stderr.write("Failed to build package bucket_delta\n")
          sys.stderr.write(cmd_op['cmd_error'].decode('utf-8'))
          sys.exit(1)
    except Exception as e:
      sys.stderr.write(str(e))
      sys.stderr.write("\n")
      sys.exit(1)

def main():
  build = BuildTool()
  build.build_binary()
  sys.stdout.write("Successfully build the bucket_delta tool\n")

if __name__ == "__main__":
  main()
