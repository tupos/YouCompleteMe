# Copyright (C) 2011-2024 YouCompleteMe contributors
#
# This file is part of YouCompleteMe.
#
# YouCompleteMe is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# YouCompleteMe is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with YouCompleteMe.  If not, see <http://www.gnu.org/licenses/>.

import base64
from functools import partial
import json
import logging
import os
import signal
import vim
from subprocess import PIPE
from tempfile import NamedTemporaryFile
from ycm import base, paths, vimsupport
from ycm.buffer import BufferDict
from ycmd import utils
from ycmd.request_wrap import RequestWrap
from ycm.omni_completer import OmniCompleter
from ycm import syntax_parse
from ycm.hierarchy_tree import HierarchyTree
from ycm.client.ycmd_keepalive import YcmdKeepalive
from ycm.client.base_request import ( BaseRequest,
                                      BuildRequestData,
                                      SendCancellationRequest )
from ycm.client.request_operation import RequestOperationManager
from ycm.client.completer_available_request import SendCompleterAvailableRequest
from ycm.client.command_request import ( CommandRequest,
                                         SendCommandRequest,
                                         SendCommandRequestAsync,
                                         GetCommandResponse,
                                         GetRawCommandResponse )
from ycm.client.language_server_state_request import (
  LanguageServerStateRequest,
  SendLanguageServerStateRequestAsync,
)
from ycm.client.completion_request import CompletionRequest
from ycm.client.rename_request import ( PrepareRenameRequest,
                                        RenameRequest )
from ycm.client.resolve_completion_request import ResolveCompletionItem
from ycm.client.signature_help_request import ( SignatureHelpRequest,
                                                SigHelpAvailableByFileType )
from ycm.client.debug_info_request import ( SendDebugInfoRequest,
                                            FormatDebugInfoResponse )
from ycm.client.omni_completion_request import OmniCompletionRequest
from ycm.client.event_notification import SendEventNotificationAsync
from ycm.client.shutdown_request import SendShutdownRequest
from ycm.client.messages_request import MessagesPoll
from ycm.document_highlights import DocumentHighlights
from ycm.document_highlights_renderer import (
  CreateDocumentHighlightsRenderer )
from ycm.semantic_highlighting_renderer import SemanticHighlightingSupported
from ycm.virtual_text import VirtualTextSupported
from ycm.work_done_progress import WorkDoneProgressState


def PatchNoProxy():
  current_value = os.environ.get( 'no_proxy', '' )
  additions = '127.0.0.1,localhost'
  os.environ[ 'no_proxy' ] = ( additions if not current_value
                               else current_value + ',' + additions )


# We need this so that Requests doesn't end up using the local HTTP proxy when
# talking to ycmd. Users should actually be setting this themselves when
# configuring a proxy server on their machine, but most don't know they need to
# or how to do it, so we do it for them.
# Relevant issues:
#  https://github.com/Valloric/YouCompleteMe/issues/641
#  https://github.com/kennethreitz/requests/issues/879
PatchNoProxy()

# Force the Python interpreter embedded in Vim (in which we are running) to
# ignore the SIGINT signal. This helps reduce the fallout of a user pressing
# Ctrl-C in Vim.
signal.signal( signal.SIGINT, signal.SIG_IGN )

HMAC_SECRET_LENGTH = 16
SERVER_SHUTDOWN_MESSAGE = (
  "The ycmd server SHUT DOWN (restart with ':YcmRestartServer')." )
EXIT_CODE_UNEXPECTED_MESSAGE = (
  "Unexpected exit code {code}. "
  "Type ':YcmToggleLogs {logfile}' to check the logs." )
CORE_UNEXPECTED_MESSAGE = (
  "Unexpected error while loading the YCM core library. "
  "Type ':YcmToggleLogs {logfile}' to check the logs." )
CORE_MISSING_MESSAGE = (
  'YCM core library not detected; you need to compile YCM before using it. '
  'Follow the instructions in the documentation.' )
CORE_OUTDATED_MESSAGE = (
  'YCM core library too old; PLEASE RECOMPILE by running the install.py '
  'script. See the documentation for more details.' )
PYTHON_TOO_OLD_MESSAGE = (
  'Your python is too old to run YCM server. '
  'Please see troubleshooting guide on YCM GitHub wiki.'
)
SERVER_IDLE_SUICIDE_SECONDS = 1800  # 30 minutes
CLIENT_LOGFILE_FORMAT = 'ycm_'
SERVER_LOGFILE_FORMAT = 'ycmd_{port}_{std}_'

# Flag to set a file handle inheritable by child processes on Windows. See
# https://msdn.microsoft.com/en-us/library/ms724935.aspx
HANDLE_FLAG_INHERIT = 0x00000001


class YouCompleteMe:
  def __init__( self, default_options = {} ):
    self._logger = logging.getLogger( 'ycm' )
    self._client_logfile = None
    self._server_stdout = None
    self._server_stderr = None
    self._server_popen = None
    self._default_options = default_options
    self._ycmd_keepalive = YcmdKeepalive()
    self._SetUpLogging()
    self._SetUpServer()
    self._ycmd_keepalive.Start()
    self._current_hierarchy = HierarchyTree()


  def InitializeCurrentHierarchy( self, items, kind ):
    return self._current_hierarchy.SetRootNode( items, kind )


  def UpdateCurrentHierarchy(
      self,
      handle: int,
      direction: str
  ) -> tuple[ object, int ]:
    if not self._current_hierarchy.UpdateChangesRoot( handle, direction ):
      items = self._ResolveHierarchyItem( handle, direction )
      self._current_hierarchy.UpdateHierarchy( handle, items, direction )

      if items is not None and direction == 'up':
        offset = sum( len( item[ 'locations' ] ) for item in items )
      else:
        offset = 0

      return self._current_hierarchy.HierarchyToLines(), offset
    else:
      location = self._current_hierarchy.HandleToRootLocation( handle )
      kind = self._current_hierarchy._kind
      self._current_hierarchy.Reset()
      items = GetRawCommandResponse(
        [ f'{ kind.title() }Hierarchy' ],
        silent = False,
        location = location,
        request_operation_manager = self._request_operation_manager
      )
      # [ 0 ] chooses the data for the 1st (and only) line.
      # [ 1 ] chooses only the handle
      handle = self.InitializeCurrentHierarchy( items, kind )[ 0 ][ 1 ]
      return self.UpdateCurrentHierarchy( handle, direction )


  def _ResolveHierarchyItem(
      self,
      handle: int,
      direction: str
  ) -> object | None:
    return GetRawCommandResponse(
      self._current_hierarchy.ResolveArguments( handle, direction ),
      silent = False,
      request_operation_manager = self._request_operation_manager
    )


  def ShouldResolveItem( self, handle : int, direction : str ):
    return self._current_hierarchy.ShouldResolveItem( handle, direction )


  def ResetCurrentHierarchy( self ):
    self._current_hierarchy.Reset()


  def JumpToHierarchyItem( self, handle ):
    self._current_hierarchy.JumpToItem(
        handle,
        self._user_options[ 'goto_buffer_command' ] )


  def _SetUpServer( self ) -> None:
    self._available_completers = {}
    self._user_notified_about_crash = False
    self._filetypes_with_keywords_loaded = set()
    self._server_is_ready_with_cache = False
    self._message_poll_requests: dict[
      str,
      MessagesPoll | None
    ] = {}
    self._work_done_progress = WorkDoneProgressState()

    self._request_operation_manager = RequestOperationManager(
      SendCancellationRequest
    )
    self._latest_completion_request = None
    self._latest_signature_help_request = None
    self._signature_help_available_requests = SigHelpAvailableByFileType()
    self._command_requests: dict[
      int,
      CommandRequest | LanguageServerStateRequest | PrepareRenameRequest
    ] = {}
    self._next_command_request_id: int = 0
    self._latest_prepare_rename_request_id: int | None = None
    self._user_options = base.GetUserOptions( self._default_options )
    self._omnicomp = OmniCompleter( self._user_options )
    self._buffers = BufferDict(
      self._user_options,
      self._request_operation_manager
    )
    self._document_highlights: DocumentHighlights = DocumentHighlights(
      self._request_operation_manager,
      CreateDocumentHighlightsRenderer()
    )

    self._SetLogLevel()

    hmac_secret = os.urandom( HMAC_SECRET_LENGTH )
    options_dict = dict( self._user_options )
    options_dict[ 'hmac_secret' ] = utils.ToUnicode(
      base64.b64encode( hmac_secret ) )
    options_dict[ 'server_keep_logfiles' ] = self._user_options[
      'keep_logfiles' ]

    # The temp options file is deleted by ycmd during startup.
    with NamedTemporaryFile( delete = False, mode = 'w+' ) as options_file:
      json.dump( options_dict, options_file )

    server_port = utils.GetUnusedLocalhostPort()

    BaseRequest.server_location = 'http://127.0.0.1:' + str( server_port )
    BaseRequest.hmac_secret = hmac_secret

    try:
      python_interpreter = paths.PathToPythonInterpreter()
    except RuntimeError as error:
      error_message = (
        f"Unable to start the ycmd server. { str( error ).rstrip( '.' ) }. "
        "Correct the error then restart the server "
        "with ':YcmRestartServer'." )
      self._logger.exception( error_message )
      vimsupport.PostVimMessage( error_message )
      return

    args = [ python_interpreter,
             paths.PathToServerScript(),
             f'--port={ server_port }',
             f'--options_file={ options_file.name }',
             f'--log={ self._user_options[ "log_level" ] }',
             f'--idle_suicide_seconds={ SERVER_IDLE_SUICIDE_SECONDS }' ]

    self._server_stdout = utils.CreateLogfile(
        SERVER_LOGFILE_FORMAT.format( port = server_port, std = 'stdout' ) )
    self._server_stderr = utils.CreateLogfile(
        SERVER_LOGFILE_FORMAT.format( port = server_port, std = 'stderr' ) )
    args.append( f'--stdout={ self._server_stdout }' )
    args.append( f'--stderr={ self._server_stderr }' )

    if self._user_options[ 'keep_logfiles' ]:
      args.append( '--keep_logfiles' )

    self._server_popen = utils.SafePopen( args, stdin_windows = PIPE,
                                          stdout = PIPE, stderr = PIPE )


  def _SetUpLogging( self ):
    def FreeFileFromOtherProcesses( file_object ):
      if utils.OnWindows():
        from ctypes import windll
        import msvcrt

        file_handle = msvcrt.get_osfhandle( file_object.fileno() )
        windll.kernel32.SetHandleInformation( file_handle,
                                              HANDLE_FLAG_INHERIT,
                                              0 )

    self._client_logfile = utils.CreateLogfile( CLIENT_LOGFILE_FORMAT )

    handler = logging.FileHandler( self._client_logfile )

    # On Windows and Python prior to 3.4, file handles are inherited by child
    # processes started with at least one replaced standard stream, which is the
    # case when we start the ycmd server (we are redirecting all standard
    # outputs into a pipe). These files cannot be removed while the child
    # processes are still up. This is not desirable for a logfile because we
    # want to remove it at Vim exit without having to wait for the ycmd server
    # to be completely shut down. We need to make the logfile handle
    # non-inheritable. See https://www.python.org/dev/peps/pep-0446 for more
    # details.
    FreeFileFromOtherProcesses( handler.stream )

    formatter = logging.Formatter( '%(asctime)s - %(levelname)s - %(message)s' )
    handler.setFormatter( formatter )

    self._logger.addHandler( handler )


  def _SetLogLevel( self ):
    log_level = self._user_options[ 'log_level' ]
    numeric_level = getattr( logging, log_level.upper(), None )
    if not isinstance( numeric_level, int ):
      raise ValueError( f'Invalid log level: { log_level }' )
    self._logger.setLevel( numeric_level )


  def IsServerAlive( self ):
    # When the process hasn't finished yet, poll() returns None.
    return bool( self._server_popen ) and self._server_popen.poll() is None


  def CheckIfServerIsReady( self ):
    if not self._server_is_ready_with_cache and self.IsServerAlive():
      self._server_is_ready_with_cache = BaseRequest().GetDataFromHandler(
          'ready', display_message = False )
    return self._server_is_ready_with_cache


  def IsServerReady( self ):
    return self._server_is_ready_with_cache


  def NotifyUserIfServerCrashed( self ):
    if ( not self._server_popen or self._user_notified_about_crash or
         self.IsServerAlive() ):
      return
    self._user_notified_about_crash = True

    return_code = self._server_popen.poll()
    logfile = os.path.basename( self._server_stderr )
    # See https://github.com/Valloric/ycmd#exit-codes for the list of exit
    # codes.
    if return_code == 3:
      error_message = CORE_UNEXPECTED_MESSAGE.format( logfile = logfile )
    elif return_code == 4:
      error_message = CORE_MISSING_MESSAGE
    elif return_code == 7:
      error_message = CORE_OUTDATED_MESSAGE
    elif return_code == 8:
      # TODO: here we could retry but discard g:ycm_server_python_interpreter
      error_message = PYTHON_TOO_OLD_MESSAGE
    else:
      error_message = EXIT_CODE_UNEXPECTED_MESSAGE.format( code = return_code,
                                                           logfile = logfile )

    if return_code != 8:
      error_message = SERVER_SHUTDOWN_MESSAGE + ' ' + error_message
    self._logger.error( error_message )
    vimsupport.PostVimMessage( error_message )


  def ServerPid( self ):
    if not self._server_popen:
      return -1
    return self._server_popen.pid


  def _ShutdownServer( self ) -> None:
    self._message_poll_requests.clear()
    SendShutdownRequest()


  def _ClearDiagnosticsUIForAllBuffers( self ) -> None:
    for buffer_number, buffer in self._buffers.items():
      if vimsupport.BufferExists( buffer_number ):
        buffer.ClearDiagnosticsUI()


  def RestartServer( self ) -> None:
    vimsupport.PostVimMessage( 'Restarting ycmd server...' )
    self._ClearDiagnosticsUIForAllBuffers()
    self._ShutdownServer()
    self._SetUpServer()


  def SendCompletionRequest(
      self,
      force_semantic: bool = False
  ) -> None:
    if self._latest_completion_request is not None:
      self._latest_completion_request.Cancel()

    request_data = BuildRequestData()
    request_data[ 'force_semantic' ] = force_semantic

    if not self.NativeFiletypeCompletionUsable():
      wrapped_request_data = RequestWrap( request_data )
      if self._omnicomp.ShouldUseNow( wrapped_request_data ):
        self._latest_completion_request = OmniCompletionRequest(
            self._omnicomp, wrapped_request_data )
        self._latest_completion_request.Start()
        return

    self._AddExtraConfDataIfNeeded( request_data )
    self._latest_completion_request = CompletionRequest(
      request_data,
      self._request_operation_manager
    )
    self._latest_completion_request.Start()


  def CompletionRequestReady( self ):
    return bool( self._latest_completion_request and
                 self._latest_completion_request.Done() )


  def GetCompletionResponse( self ):
    return self._latest_completion_request.Response()


  def SignatureHelpAvailableRequestComplete( self, filetype, send_new=True ):
    """Triggers or polls signature help available request. Returns whether or
    not the request is complete. When send_new is False, won't send a new
    request, only return the current status (This is used by the tests)"""
    if not send_new and filetype not in self._signature_help_available_requests:
      return False

    return self._signature_help_available_requests[ filetype ].Done()


  def SendSignatureHelpRequest(
      self,
      signature_help_state: str ) -> bool:
    """Send a signature help request, if we're ready to. Return whether or not a
    request was sent (and should be checked later)"""
    if not self.NativeFiletypeCompletionUsable():
      return False

    for filetype in vimsupport.CurrentFiletypes():
      if not self.SignatureHelpAvailableRequestComplete( filetype ):
        continue

      sig_help_available = self._signature_help_available_requests[
          filetype ].Response()
      if sig_help_available == 'NO':
        continue

      if sig_help_available == 'PENDING':
        # Send another /signature_help_available request
        self._signature_help_available_requests[ filetype ].Start( filetype )
        continue

      if not self._latest_completion_request:
        return False

      request_data = self._latest_completion_request.request_data.copy()
      request_data[ 'signature_help_state' ] = signature_help_state

      self._AddExtraConfDataIfNeeded( request_data )

      if self._latest_signature_help_request is not None:
        self._latest_signature_help_request.Reset()

      self._latest_signature_help_request = SignatureHelpRequest(
        request_data,
        self._request_operation_manager
      )
      self._latest_signature_help_request.Start()
      return True

    return False


  def SignatureHelpRequestReady( self ):
    return bool( self._latest_signature_help_request and
                 self._latest_signature_help_request.Done() )


  def GetSignatureHelpResponse( self ):
    return self._latest_signature_help_request.Response()


  def ClearSignatureHelp( self ) -> None:
    if self._latest_signature_help_request:
      self._latest_signature_help_request.Reset()


  def _GetCommandRequestArguments( self,
                                   arguments,
                                   has_range,
                                   start_line,
                                   end_line ):
    extra_data = {
      'options': {
        'tab_size': vimsupport.GetIntValue( 'shiftwidth()' ),
        'insert_spaces': vimsupport.GetBoolValue( '&expandtab' )
      }
    }

    final_arguments = []
    for argument in arguments:
      if argument.startswith( 'ft=' ):
        extra_data[ 'completer_target' ] = argument[ 3: ]
        continue
      elif argument.startswith( '--bufnr=' ):
        extra_data[ 'bufnr' ] = int( argument[ len( '--bufnr=' ): ] )
        continue

      final_arguments.append( argument )

    if has_range:
      extra_data.update( vimsupport.BuildRange( start_line, end_line ) )
    self._AddExtraConfDataIfNeeded( extra_data )

    return final_arguments, extra_data



  def SendCommandRequest(
      self,
      arguments: list[ str ],
      modifiers: str,
      has_range: bool,
      start_line: int,
      end_line: int
  ) -> object | None:
    final_arguments, extra_data = self._GetCommandRequestArguments(
      arguments,
      has_range,
      start_line,
      end_line )
    return SendCommandRequest(
      final_arguments,
      modifiers,
      self._user_options[ 'goto_buffer_command' ],
      extra_data,
      response_handler = self._HandleCommandResponse,
      request_operation_manager = self._request_operation_manager
    )


  def GetCommandResponse(
      self,
      arguments: list[ str ]
  ) -> str:
    final_arguments, extra_data = self._GetCommandRequestArguments(
      arguments,
      False,
      0,
      0 )
    return GetCommandResponse(
      final_arguments,
      extra_data,
      response_handler = self._HandleCommandResponse,
      request_operation_manager = self._request_operation_manager
    )


  def SendCommandRequestAsync(
      self,
      arguments: list[ str ],
      silent: bool = True,
      location: tuple[ str, int, int ] | None = None
  ) -> int:
    final_arguments, extra_data = self._GetCommandRequestArguments(
      arguments,
      False,
      0,
      0 )

    request_id = self._next_command_request_id
    self._next_command_request_id += 1
    self._command_requests[ request_id ] = SendCommandRequestAsync(
      final_arguments,
      extra_data,
      silent,
      location = location,
      response_handler = self._HandleCommandResponse,
      request_operation_manager = self._request_operation_manager
    )
    return request_id


  def SendPrepareRenameRequestAsync( self ) -> int:
    if self._latest_prepare_rename_request_id is not None:
      self.FlushCommandRequest(
        self._latest_prepare_rename_request_id
      )

    request = PrepareRenameRequest(
      self._request_operation_manager
    )
    request.Start()

    request_id = self._next_command_request_id
    self._next_command_request_id += 1
    self._command_requests[ request_id ] = request
    self._latest_prepare_rename_request_id = request_id
    return request_id


  def SendPreparedRenameRequestAsync(
      self,
      new_name: str
  ) -> int:
    _, extra_data = self._GetCommandRequestArguments(
      [ 'RefactorRename' ],
      False,
      0,
      0
    )
    request = RenameRequest(
      new_name,
      extra_data,
      self._user_options[ 'goto_buffer_command' ],
      self._HandleCommandResponse,
      self._request_operation_manager
    )
    request.Start()

    request_id = self._next_command_request_id
    self._next_command_request_id += 1
    self._command_requests[ request_id ] = request
    return request_id


  def GetCommandRequest(
      self,
      request_id: int
  ) -> (
      CommandRequest |
      LanguageServerStateRequest |
      PrepareRenameRequest |
      None
  ):
    return self._command_requests.get( request_id )


  def FlushCommandRequest( self, request_id: int ) -> None:
    request = self._command_requests.pop( request_id, None )
    if request_id == self._latest_prepare_rename_request_id:
      self._latest_prepare_rename_request_id = None
    if request is not None:
      request.Cancel()


  def SendLanguageServerStateRequestAsync(
      self,
      enabled: bool,
      filetype: str | None
  ) -> int:
    request_id = self._next_command_request_id
    self._next_command_request_id += 1
    self._command_requests[ request_id ] = (
      SendLanguageServerStateRequestAsync(
        enabled,
        filetype,
        lambda response: self._HandleLanguageServerStateResponse(
          enabled,
          response
        )
      )
    )
    return request_id


  def GetDefinedSubcommands( self ):
    request = BaseRequest()
    subcommands = request.PostDataToHandler( BuildRequestData(),
                                             'defined_subcommands' )
    return subcommands if subcommands else []


  def GetCurrentCompletionRequest( self ):
    return self._latest_completion_request


  def GetOmniCompleter( self ):
    return self._omnicomp


  def FiletypeCompleterExistsForFiletype( self, filetype ):
    try:
      return self._available_completers[ filetype ]
    except KeyError:
      pass

    exists_completer = SendCompleterAvailableRequest( filetype )
    if exists_completer is None:
      return False

    self._available_completers[ filetype ] = exists_completer
    return exists_completer


  def NativeFiletypeCompletionAvailable( self ):
    return any( self.FiletypeCompleterExistsForFiletype( x ) for x in
                vimsupport.CurrentFiletypes() )


  def NativeFiletypeCompletionUsable( self ):
    disabled_filetypes = self._user_options[
      'filetype_specific_completion_to_disable' ]
    return ( vimsupport.CurrentFiletypesEnabled( disabled_filetypes ) and
             self.NativeFiletypeCompletionAvailable() )


  def NeedsReparse( self ):
    return self.CurrentBuffer().NeedsReparse()


  def UpdateWithNewDiagnosticsForFile( self, filepath, diagnostics ):
    if not self._user_options[ 'show_diagnostics_ui' ]:
      return

    bufnr = vimsupport.GetBufferNumberForFilename( filepath )
    if bufnr in self._buffers and vimsupport.BufferIsVisible( bufnr ):
      # Note: We only update location lists, etc. for visible buffers, because
      # otherwise we default to using the current location list and the results
      # are that non-visible buffer errors clobber visible ones.
      self._buffers[ bufnr ].UpdateWithNewDiagnostics( diagnostics, True )
    else:
      # The project contains errors in file "filepath", but that file is not
      # open in any buffer. This happens for Language Server Protocol-based
      # completers, as they return diagnostics for the entire "project"
      # asynchronously (rather than per-file in the response to the parse
      # request).
      #
      # There are a number of possible approaches for
      # this, but for now we simply ignore them. Other options include:
      # - Use the QuickFix list to report project errors?
      # - Use a special buffer for project errors
      # - Put them in the location list of whatever the "current" buffer is
      # - Store them in case the buffer is opened later
      # - add a :YcmProjectDiags command
      # - Add them to errror/warning _counts_ but not any actual location list
      #   or other
      # - etc.
      #
      # However, none of those options are great, and lead to their own
      # complexities. So for now, we just ignore these diagnostics for files not
      # open in any buffer.
      pass


  def RegisterMessagePoll( self, buffer_number: int ) -> None:
    for filetype in vimsupport.GetBufferFiletypes( buffer_number ):
      if self._message_poll_requests.get( filetype ) is None:
        self._message_poll_requests[ filetype ] = MessagesPoll(
          buffer_number
        )


  def RegisterMessagePolls(
      self,
      buffer_numbers: list[ int ]
  ) -> None:
    for buffer_number in buffer_numbers:
      self.RegisterMessagePoll( buffer_number )


  def RebuildMessagePolls(
      self,
      buffer_numbers: list[ int ]
  ) -> None:
    self._message_poll_requests.clear()
    self.RegisterMessagePolls( buffer_numbers )


  def StartMessagePollCallbacks( self ) -> bool:
    schedule = getattr( vim, 'async_call', None )
    if not callable( schedule ):
      return False

    if self.IsServerAlive() and self.IsServerReady():
      for filetype, message_poll in self._message_poll_requests.items():
        if message_poll is not None:
          message_poll.Start(
            partial( schedule, self._OnMessagePollResponse, filetype ) )

    return True


  def _OnMessagePollResponse(
      self,
      filetype: str,
      message_poll: MessagesPoll
  ) -> None:
    if self._message_poll_requests.get( filetype ) is not message_poll:
      return

    if self.IsServerAlive():
      poll_again, _ = message_poll.ConsumeResponse( self )
      if self._message_poll_requests.get( filetype ) is not message_poll:
        return
      if poll_again:
        message_poll.Start()
      else:
        self._message_poll_requests[ filetype ] = None
    else:
      self._message_poll_requests.clear()
      self._work_done_progress.Clear()

    vim.call( 'youcompleteme#ApplyWorkDoneProgress',
              self._work_done_progress.Items() )


  def OnPeriodicTick( self ) -> dict[ str, object ]:
    poll_again = False
    messages_consumed = False

    if not self.IsServerAlive():
      # Server has died. We'll reset when the server is started again.
      self._work_done_progress.Clear()
    elif not self.IsServerReady():
      # Try again in a jiffy
      poll_again = True
    else:
      for filetype, message_poll in self._message_poll_requests.items():
        if message_poll is None:
          continue

        request_poll_again, request_messages_consumed = message_poll.Poll(
          self
        )
        messages_consumed = (
          messages_consumed or request_messages_consumed
        )
        if not request_poll_again:
          self._message_poll_requests[ filetype ] = None

      poll_again = any( self._message_poll_requests.values() )

    return {
      'poll_again': poll_again,
      'work_done_progress': self._work_done_progress.Items(),
      'messages_consumed': messages_consumed,
    }


  def OnFileReadyToParse( self ):
    if not self.IsServerAlive():
      self.NotifyUserIfServerCrashed()
      return

    if not self.IsServerReady():
      return

    extra_data = {}
    self._AddTagsFilesIfNeeded( extra_data )
    self._AddSyntaxDataIfNeeded( extra_data )
    self._AddExtraConfDataIfNeeded( extra_data )

    self.CurrentBuffer().SendParseRequest( extra_data )


  def OnFileSave( self, saved_buffer_number ):
    SendEventNotificationAsync( 'FileSave', saved_buffer_number )


  def OnBufferUnload( self, deleted_buffer_number: int ) -> None:
    buffer = self._buffers.get( deleted_buffer_number )
    if buffer is not None:
      buffer.semantic_highlighting.Cancel()
      buffer.inlay_hints.Cancel()

    SendEventNotificationAsync( 'BufferUnload', deleted_buffer_number )


  def UpdateMatches( self ):
    self.CurrentBuffer().UpdateMatches()


  def OnFileTypeSet( self ):
    buffer_number = vimsupport.GetCurrentBufferNumber()
    filetypes = vimsupport.CurrentFiletypes()
    self._buffers[ buffer_number ].UpdateFromFileTypes( filetypes )
    self.OnBufferVisit()


  def OnBufferVisit( self ):
    for filetype in vimsupport.CurrentFiletypes():
      # Send the signature help available request for these filetypes if we need
      # to (as a side effect of checking if it is complete)
      self.SignatureHelpAvailableRequestComplete( filetype, True )

    extra_data = {}
    self._AddUltiSnipsDataIfNeeded( extra_data )
    SendEventNotificationAsync( 'BufferVisit', extra_data = extra_data )


  def CurrentBuffer( self ):
    return self.Buffer( vimsupport.GetCurrentBufferNumber() )


  def Buffer( self, bufnr ):
    return self._buffers[ bufnr ]


  def OnInsertEnter( self ):
    if not self._user_options[ 'update_diagnostics_in_insert_mode' ]:
      self.CurrentBuffer().ClearDiagnosticsUI()


  def OnInsertLeave( self ):
    async_diags = any( self._message_poll_requests.get( filetype )
                      for filetype in vimsupport.CurrentFiletypes() )
    if ( not self._user_options[ 'update_diagnostics_in_insert_mode' ] and
         ( async_diags or not self.CurrentBuffer().ParseRequestPending() ) ):
      self.CurrentBuffer().RefreshDiagnosticsUI()
    SendEventNotificationAsync( 'InsertLeave' )


  def InitialiseDocumentHighlights( self ) -> bool:
    return self._document_highlights.Initialise()


  def RequestDocumentHighlights( self ) -> None:
    self._document_highlights.Request()


  def DocumentHighlightsReady( self ) -> bool:
    return self._document_highlights.Ready()


  def UpdateDocumentHighlights( self ) -> None:
    self._document_highlights.Update()


  def ClearDocumentHighlights( self ) -> None:
    self._document_highlights.Clear()


  def OnCursorMoved( self ):
    self.CurrentBuffer().OnCursorMoved()


  def _CleanLogfile( self ):
    logging.shutdown()
    if not self._user_options[ 'keep_logfiles' ]:
      if self._client_logfile:
        utils.RemoveIfExists( self._client_logfile )


  def OnVimLeave( self ):
    self._ShutdownServer()
    self._CleanLogfile()


  def OnCurrentIdentifierFinished( self ):
    SendEventNotificationAsync( 'CurrentIdentifierFinished' )


  def OnCompleteDone( self ):
    completion_request = self.GetCurrentCompletionRequest()
    if completion_request:
      completion_request.OnCompleteDone()


  def ResolveCompletionItem(
      self,
      item: dict[ str, object ]
  ) -> bool:
    # Note: As mentioned elsewhere, we replace the current completion request
    # with a resolve request. It's not valid to have simultaneous resolve and
    # completion requests, because the resolve request uses the request data
    # from the last completion request and is therefore dependent on it not
    # having changed.
    #
    # The result of this is that self.GetCurrentCompletionRequest() might return
    # either a completion request of a resolve request and it's the
    # responsibility of the vimscript code to ensure that it only does one at a
    # time. This is handled by re-using the same poller for completions and
    # resolves.
    completion_request = self.GetCurrentCompletionRequest()
    if not completion_request:
      return False

    request = ResolveCompletionItem(
      completion_request,
      item,
      self._request_operation_manager
    )
    if not request:
      return False

    self._latest_completion_request = request
    return True


  def GetErrorCount( self ):
    return self.CurrentBuffer().GetErrorCount()


  def GetWarningCount( self ):
    return self.CurrentBuffer().GetWarningCount()


  def UpdateWorkDoneProgress( self, progress ):
    self._work_done_progress.Update( progress )


  def ClearWorkDoneProgress( self, cleanup: object ) -> None:
    if not isinstance( cleanup, dict ):
      return
    self._work_done_progress.ClearForServerGeneration(
      cleanup.get( 'server' ),
      cleanup.get( 'connection_generation' ) )


  def _HandleCommandResponse( self, response: object ) -> None:
    if isinstance( response, dict ):
      self.ClearWorkDoneProgress(
        response.get( 'work_done_progress_cleanup' ) )


  def _HandleLanguageServerStateResponse(
      self,
      enabled: bool,
      response: object
  ) -> None:
    if not isinstance( response, dict ):
      return

    progress_cleanups = response.get( 'work_done_progress_cleanups' )
    if isinstance( progress_cleanups, list ):
      for cleanup in progress_cleanups:
        self.ClearWorkDoneProgress( cleanup )

    if enabled:
      return

    response_filetypes = response.get( 'filetypes' )
    if response_filetypes is None:
      filetypes: list[ str ] | None = None
    elif isinstance( response_filetypes, list ):
      filetypes = [
        filetype
        for filetype in response_filetypes
        if isinstance( filetype, str )
      ]
    else:
      return

    filetype_set = set( filetypes ) if filetypes is not None else None
    for buffer_number, buffer in self._buffers.items():
      if not vimsupport.BufferExists( buffer_number ):
        continue
      if (
        filetype_set is not None and
        filetype_set.isdisjoint( buffer.Filetypes() )
      ):
        continue

      buffer.ClearDiagnosticsUI()
      buffer.semantic_highlighting.Clear()
      buffer.inlay_hints.Cancel()
      buffer.inlay_hints.Clear()


  def GetWorkDoneProgress( self ):
    return self._work_done_progress.Items()


  def _PopulateLocationListWithLatestDiagnostics( self ):
    return self.CurrentBuffer().PopulateLocationList(
        self._user_options[ 'open_loclist_on_ycm_diags' ] )


  def FileParseRequestReady( self ):
    # Return True if server is not ready yet, to stop repeating check timer.
    return ( not self.IsServerReady() or
             self.CurrentBuffer().FileParseRequestReady() )


  def HandleFileParseRequest( self, block = False ):
    if not self.IsServerReady():
      return

    current_buffer = self.CurrentBuffer()
    # Order is important here:
    # FileParseRequestReady has a low cost, while
    # NativeFiletypeCompletionUsable is a blocking server request
    if ( not current_buffer.IsResponseHandled() and
         current_buffer.FileParseRequestReady( block ) and
         self.NativeFiletypeCompletionUsable() ):

      if self._user_options[ 'show_diagnostics_ui' ]:
        # Forcefuly update the location list, etc. from the parse request when
        # doing something like :YcmDiags
        async_diags = any( self._message_poll_requests.get( filetype )
                           for filetype in vimsupport.CurrentFiletypes() )
        current_buffer.UpdateDiagnostics( block or not async_diags )
      else:
        # If the user disabled diagnostics, we just want to check
        # the _latest_file_parse_request for any exception or UnknownExtraConf
        # response, to allow the server to raise configuration warnings, etc.
        # to the user. We ignore any other supplied data.
        current_buffer.GetResponse()

      # We set the file parse request as handled because we want to prevent
      # repeated issuing of the same warnings/errors/prompts. Setting this
      # makes IsRequestHandled return True until the next request is created.
      #
      # Note: it is the server's responsibility to determine the frequency of
      # error/warning/prompts when receiving a FileReadyToParse event, but
      # it is our responsibility to ensure that we only apply the
      # warning/error/prompt received once (for each event).
      current_buffer.MarkResponseHandled()


  def ShouldResendFileParseRequest( self ):
    return self.CurrentBuffer().ShouldResendParseRequest()


  def DebugInfo( self ) -> str:
    debug_info = ''
    if self._client_logfile:
      debug_info += f'Client logfile: { self._client_logfile }\n'
    extra_data = {}
    self._AddExtraConfDataIfNeeded( extra_data )
    debug_info += FormatDebugInfoResponse( SendDebugInfoRequest( extra_data ) )
    debug_info += f'Server running at: { BaseRequest.server_location }\n'
    if self._server_popen:
      debug_info += f'Server process ID: { self._server_popen.pid }\n'
    if self._server_stdout and self._server_stderr:
      debug_info += ( 'Server logfiles:\n'
                      f'  { self._server_stdout }\n'
                      f'  { self._server_stderr }' )
    debug_info += ( '\nSemantic highlighting supported: ' +
                    str( SemanticHighlightingSupported() ) )
    debug_info += ( '\nVirtual text supported: ' +
                    str( VirtualTextSupported() ) )
    debug_info += ( '\nPopup or floating windows supported: ' +
                    str( vimsupport.EditorSupportsPopupWindows() ) )
    return debug_info


  def GetLogfiles( self ):
    logfiles_list = [ self._client_logfile,
                      self._server_stdout,
                      self._server_stderr ]

    extra_data = {}
    self._AddExtraConfDataIfNeeded( extra_data )
    debug_info = SendDebugInfoRequest( extra_data )
    if debug_info:
      completer = debug_info[ 'completer' ]
      if completer:
        for server in completer[ 'servers' ]:
          logfiles_list.extend( server[ 'logfiles' ] )

    logfiles = {}
    for logfile in logfiles_list:
      logfiles[ os.path.basename( logfile ) ] = logfile
    return logfiles


  def _OpenLogfile( self, size, mods, logfile ):
    # Open log files in a horizontal window with the same behavior as the
    # preview window (same height and winfixheight enabled). Automatically
    # watch for changes. Set the cursor position at the end of the file.
    if not size:
      size = vimsupport.GetIntValue( '&previewheight' )

    options = {
      'size': size,
      'fix': True,
      'focus': False,
      'watch': True,
      'position': 'end',
      'mods': mods
    }

    vimsupport.OpenFilename( logfile, options )


  def _CloseLogfile( self, logfile ):
    vimsupport.CloseBuffersForFilename( logfile )


  def ToggleLogs( self, size, mods, *filenames ):
    logfiles = self.GetLogfiles()
    if not filenames:
      sorted_logfiles = sorted( logfiles )
      try:
        logfile_index = vimsupport.SelectFromList(
          'Which logfile do you wish to open (or close if already open)?',
          sorted_logfiles )
      except RuntimeError as e:
        vimsupport.PostVimMessage( str( e ) )
        return

      logfile = logfiles[ sorted_logfiles[ logfile_index ] ]
      if not vimsupport.BufferIsVisibleForFilename( logfile ):
        self._OpenLogfile( size, mods, logfile )
      else:
        self._CloseLogfile( logfile )
      return

    for filename in set( filenames ):
      if filename not in logfiles:
        continue

      logfile = logfiles[ filename ]

      if not vimsupport.BufferIsVisibleForFilename( logfile ):
        self._OpenLogfile( size, mods, logfile )
        continue

      self._CloseLogfile( logfile )


  def ShowDetailedDiagnostic( self, message_in_popup: bool ) -> None:
    detailed_diagnostic: dict[ str, object ] | None = (
      BaseRequest().PostDataToHandler(
        BuildRequestData(), 'detailed_diagnostic' )
    )
    if not detailed_diagnostic or 'message' not in detailed_diagnostic:
      return

    message: str = detailed_diagnostic[ 'message' ]
    if not (
        message_in_popup and
        vimsupport.GetBoolValue(
          'youcompleteme#diagnostic_popup#Supported()'
        )
    ):
      vimsupport.PostVimMessage( message, warning = False )
      return

    buffer_number: int = vimsupport.GetCurrentBufferNumber()
    cursor_position: list[ int ] = [
      int( vim.current.window.cursor[ 0 ] ),
      int( vim.current.window.cursor[ 1 ] ) + 1,
    ]
    matching_diagnostic: dict[ str, object ] = {}
    for diagnostic in self._buffers[
        buffer_number ].DiagnosticsForLine( cursor_position[ 0 ] ):
      if message == diagnostic[ 'text' ]:
        matching_diagnostic = diagnostic
        break

    encoded_diagnostic: str = vimsupport.EscapeForVim(
      json.dumps( matching_diagnostic )
    )
    lines: list[ str ] = message.split( '\n' )
    vim.eval(
      f'youcompleteme#diagnostic_popup#Show( '
      f'{ json.dumps( lines ) }, '
      f'{ buffer_number }, '
      f'{ json.dumps( cursor_position ) }, '
      f"json_decode( '{ encoded_diagnostic }' ) )"
    )


  def ForceCompileAndDiagnostics( self ):
    if not self.NativeFiletypeCompletionUsable():
      vimsupport.PostVimMessage(
          'Native filetype completion not supported for current file, '
          'cannot force recompilation.', warning = False )
      return False
    vimsupport.PostVimMessage(
        'Forcing compilation, this will block Vim until done.',
        warning = False )
    self.OnFileReadyToParse()
    self.HandleFileParseRequest( block = True )
    vimsupport.PostVimMessage( 'Diagnostics refreshed', warning = False )
    return True


  def ShowDiagnostics( self ):
    if not self.ForceCompileAndDiagnostics():
      return

    if not self._PopulateLocationListWithLatestDiagnostics():
      vimsupport.PostVimMessage( 'No warnings or errors detected.',
                                 warning = False )
      return

    if self._user_options[ 'open_loclist_on_ycm_diags' ]:
      vimsupport.OpenLocationList( focus = True )


  def FilterAndSortItems( self,
                          items,
                          sort_property,
                          query,
                          max_items = 0 ):
    return BaseRequest().PostDataToHandler( {
      'candidates': items,
      'sort_property': sort_property,
      'max_num_candidates': max_items,
      'query': vimsupport.ToUnicode( query )
    }, 'filter_and_sort_candidates' )


  def _AddSyntaxDataIfNeeded( self, extra_data ):
    if not self._user_options[ 'seed_identifiers_with_syntax' ]:
      return
    filetype = vimsupport.CurrentFiletypes()[ 0 ]
    if filetype in self._filetypes_with_keywords_loaded:
      return

    if self.IsServerReady():
      self._filetypes_with_keywords_loaded.add( filetype )
    extra_data[ 'syntax_keywords' ] = list(
       syntax_parse.SyntaxKeywordsForCurrentBuffer() )


  def _AddTagsFilesIfNeeded( self, extra_data ):
    def GetTagFiles():
      tag_files = vim.eval( 'tagfiles()' )
      return [ ( os.path.join( utils.GetCurrentDirectory(), tag_file )
                 if not os.path.isabs( tag_file ) else tag_file )
               for tag_file in tag_files ]

    if not self._user_options[ 'collect_identifiers_from_tags_files' ]:
      return
    extra_data[ 'tag_files' ] = GetTagFiles()


  def _AddExtraConfDataIfNeeded( self, extra_data ):
    def BuildExtraConfData( extra_conf_vim_data ):
      extra_conf_data = {}
      for expr in extra_conf_vim_data:
        try:
          extra_conf_data[ expr ] = vimsupport.VimExpressionToPythonType( expr )
        except vim.error:
          message = (
            f"Error evaluating '{ expr }' in the 'g:ycm_extra_conf_vim_data' "
            "option." )
          vimsupport.PostVimMessage( message, truncate = True )
          self._logger.exception( message )
      return extra_conf_data

    extra_conf_vim_data = self._user_options[ 'extra_conf_vim_data' ]
    if extra_conf_vim_data:
      extra_data[ 'extra_conf_data' ] = BuildExtraConfData(
        extra_conf_vim_data )


  def _AddUltiSnipsDataIfNeeded( self, extra_data ):
    # See :h UltiSnips#SnippetsInCurrentScope.
    try:
      vim.eval( 'UltiSnips#SnippetsInCurrentScope( 1 )' )
    except vim.error:
      return

    snippets = vimsupport.GetVariableValue( 'g:current_ulti_dict_info' )
    extra_data[ 'ultisnips_snippets' ] = [
      { 'trigger': trigger,
        'description': snippet[ 'description' ] }
      for trigger, snippet in snippets.items()
    ]
